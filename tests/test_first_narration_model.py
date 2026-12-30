"""The first narration of a project that names no speech model.

The whole way runs for real: the app, its queue and worker, the request and
the decoded sound. Only the Manager's answers and the speech engine are
stand-ins, and the engine refuses a model it does not have, as audio.cpp does.
"""

from __future__ import annotations

import io
import json
import threading
import wave
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from pandrator.logic import tts_handler
from pandrator.logic.tts_service_catalogue import AUDIO_CPP_DEFAULT_MODEL as BASE
from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.accounts.identity import initial_personal_workspace
from pandrator.web.api import create_app
from pandrator.web.credentials.manager_proxy import ManagerProxyError
from pandrator.web.db import models as m
from pandrator.web.jobs.jobs import Worker
from pandrator.web.providers import installed_speech_model
from pandrator.web.providers.installed_speech_model import SECTION, SpeechVoiceNotChosen
from tests.web_test_support import prepare_web_test_data_root

KOKORO = "kokoro_82m_q8_0"
CUSTOM = "qwen3_tts_1_7b_customvoice_q8_0"
POCKET = "pocket_tts_english_q8_0"
MUSIC = "stable_audio_3_small_sfx_q8_0"


@pytest.fixture
def engine():
    """An audio.cpp on a free port that speaks only with the models it has."""
    body = io.BytesIO()
    with wave.open(body, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(24000)
        output.writeframes(b"\x10\x10" * 12000)
    sound = body.getvalue()

    class Engine(BaseHTTPRequestHandler):
        models: list[str] = []
        spoken: list[dict] = []

        def log_message(self, *_args):
            pass

        def answer(self, status, content, kind="application/json"):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self):
            models = [{"id": item} for item in self.models]
            answer = {"status": "ok", "data": models, "voices": []}
            self.answer(200, json.dumps(answer).encode())

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.spoken.append(payload)
            if payload.get("model") not in self.models:
                message = f"unknown model: {payload.get('model')}"
                self.answer(400, json.dumps({"error": {"message": message}}).encode())
                return
            self.answer(200, sound, "audio/wav")

    Engine.models, Engine.spoken = [], []
    server = ThreadingHTTPServer(("127.0.0.1", 0), Engine)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    Engine.url = f"http://127.0.0.1:{server.server_port}"
    yield Engine
    server.shutdown()
    server.server_close()
    thread.join(timeout=30)


class Studio:
    def __init__(self, root, engine, monkeypatch):
        prepare_web_test_data_root(root)
        tokens = BootstrapTokenStore()
        app = create_app(data_root=root, testing=True, bootstrap_tokens=tokens)
        self.client = app.test_client()
        csrf = self.client.post("/api/v1/auth/bootstrap", json={"token": tokens.issue()})
        self.headers = {"X-CSRF-Token": csrf.get_json()["csrf_token"]}
        self.services = app.extensions["pandrator"]
        self.database = self.services["database"]
        self.engine = engine
        bridge = self.services["tts_catalogue"].manager_bridge
        monkeypatch.setattr(bridge, "descriptor_path", "present")
        monkeypatch.setattr(bridge, "inventory", self.inventory)
        monkeypatch.setattr(
            bridge,
            "managed_service",
            lambda _id: {"endpoint": engine.url, "health": {"state": "healthy"}},
        )
        self.manager_answers = True

    def inventory(self):
        if not self.manager_answers:
            raise ManagerProxyError("manager_unavailable", "The Manager does not answer.")
        return {
            "components": [
                {
                    "definition": {"id": "audio_cpp"},
                    "inspection": {
                        "state": "present",
                        "installed_model_ids": [*self.engine.models, MUSIC],
                    },
                }
            ],
            "services": [{"id": "tts.audio_cpp", "endpoint": self.engine.url}],
        }

    def post(self, path, payload=None, **headers):
        return self.client.post(
            f"/api/v1{path}", json=payload or {}, headers={**self.headers, **headers}
        )

    def project(self, language="en", **segment):
        response = self.post(
            "/sessions",
            {"name": f"First {uuid4()}", "workflow_kind": "voiceover", "source_language": language},
        )
        assert response.status_code == 201, response.get_json()
        session_id = response.get_json()["id"]
        self.services["generation"].create_plan(
            session_id,
            source_revision_id=None,
            settings={},
            segments=[{"text": "A short sentence.", **segment}],
        )
        return session_id

    def choose(self, session_id, **tts):
        current = self.client.get(f"/api/v1/sessions/{session_id}/settings/tts").get_json()
        response = self.client.put(
            f"/api/v1/sessions/{session_id}/settings/tts",
            json={"value": tts},
            headers={**self.headers, "If-Match": str(current["revision"])},
        )
        assert response.status_code == 200, response.get_json()

    def start(self, session_id, **payload):
        return self.post(f"/sessions/{session_id}/generation-runs", payload)

    def work(self):
        worker = Worker(
            self.services["jobs"], "first-narration", self.services["workflow_handlers"].handlers()
        )
        while worker.run_once():
            pass

    def jobs(self):
        with self.database.session() as session:
            return session.scalar(select(func.count()).select_from(m.Job))

    def last_job(self):
        with self.database.session() as session:
            job = session.scalar(select(m.Job).order_by(m.Job.created_at.desc()).limit(1))
            return job.status, job.error_message

    def kept(self, session_id):
        with self.database.session() as session:
            row = session.get(m.SessionSetting, (session_id, SECTION))
            return row.value_json if row else None

    def segments(self, session_id):
        return self.services["generation"].list_segments(session_id)["items"]

    @staticmethod
    def sounds(segment):
        return any(take["is_active"] and take["artifact_id"] for take in segment["takes"])

    def narrate(self, session_id, **payload):
        """Generate, and return the model and voice the engine was asked for."""
        response = self.start(session_id, **payload)
        assert response.status_code == 202, response.get_json()
        self.engine.spoken.clear()
        self.work()
        assert self.last_job()[0] == "succeeded", self.last_job()
        segments = self.segments(session_id)
        assert all(self.sounds(item) for item in segments), segments
        return self.engine.spoken[-1]["model"], self.engine.spoken[-1].get("voice")


@pytest.fixture
def studio(tmp_path, engine, monkeypatch):
    result = Studio(tmp_path, engine, monkeypatch)
    yield result
    result.services["tts_catalogue"].close()
    result.services["tts_catalogue"].providers.close()
    result.database.dispose()


@pytest.mark.parametrize(
    ("model", "language", "voice"),
    [(KOKORO, "en", "af_heart"), (KOKORO, "fr", "ff_siwis"), (CUSTOM, "en", "Aiden")],
)
def test_a_new_project_speaks_with_the_only_installed_model(studio, model, language, voice):
    studio.engine.models = [model]
    session_id = studio.project(language)
    assert studio.narrate(session_id) == (model, voice)
    # The settings page and the segment list agree with what was spoken.
    settings = studio.client.get(f"/api/v1/sessions/{session_id}/settings/tts").get_json()
    assert settings["tts_route"]["model"] == model
    assert studio.segments(session_id)[0]["has_reusable_take"] is True


def test_the_generate_button_works_with_the_blank_model_the_page_sends(studio, monkeypatch):
    studio.engine.models = [KOKORO]
    monkeypatch.setattr(
        "pandrator.logic.text_preprocessor.preprocess_text",
        lambda *_args, **_kwargs: [{"text": "A short sentence.", "paragraph": "yes"}],
    )
    session_id = studio.post(
        "/sessions", {"name": "Book", "workflow_kind": "audiobook", "source_language": "en"}
    ).get_json()["id"]
    upload = studio.client.post(
        "/api/v1/uploads",
        data={"session_id": session_id, "file": (io.BytesIO(b"A short sentence."), "a.txt")},
        headers=studio.headers,
    )
    assert upload.status_code == 201, upload.get_json()
    blank = {"service": "audio_cpp", "model": "", "voice": ""}
    response = studio.post(
        f"/sessions/{session_id}/stages/generate_audio/run",
        {
            "model": "",
            "llm_tts_optimization": False,
            "llm_tts_document_optimization": False,
            "stage_settings": {
                "clean_source": {"agentic": False},
                "prepare_text": {"enable_nemo_normalization": False},
                "generate_audio": blank,
            },
        },
    )
    assert response.status_code == 202, response.get_json()
    studio.work()
    assert studio.last_job()[0] == "succeeded", studio.last_job()
    assert {item["model"] for item in studio.engine.spoken} == {KOKORO}
    assert studio.sounds(studio.segments(session_id)[0])


@pytest.mark.parametrize("installed", [[KOKORO, POCKET], []])
def test_nothing_to_decide_with_is_refused_before_a_job(studio, installed):
    studio.engine.models = installed
    session_id = studio.project()
    before = studio.jobs()
    link = {"settings_url": f"/sessions/{session_id}/voice"}
    for response in (
        studio.start(session_id),
        studio.post(
            f"/sessions/{session_id}/generation-admissions",
            **{"Idempotency-Key": "first-narration-0001"},
        ),
        studio.post(f"/sessions/{session_id}/generation-runs/preview"),
        studio.post(f"/sessions/{session_id}/stages/generate_audio/run"),
        studio.post(f"/sessions/{session_id}/workflow-plans", {"target_stage": "generate_audio"}),
        studio.post(
            f"/sessions/{session_id}/audiobook-generation-preparation",
            {"speech_plan_revision_id": "any"},
        ),
    ):
        error = response.get_json()["error"]
        assert response.status_code == 409, error
        assert error["code"] == "speech_voice_not_chosen"
        assert error["message"].startswith("Choose a voice first")
        assert error["details"].items() >= link.items()
    assert studio.jobs() == before
    assert studio.kept(session_id) is None


def test_the_last_used_model_decides_between_several(studio):
    studio.engine.models = [KOKORO, POCKET]
    first = studio.project()
    studio.choose(first, model=KOKORO, voice="bf_emma")
    assert studio.narrate(first) == (KOKORO, "bf_emma")
    assert studio.narrate(studio.project()) == (KOKORO, "bf_emma")
    # A ready-made English voice does not read French.
    assert studio.narrate(studio.project("fr")) == (KOKORO, "ff_siwis")


def _add_run(studio, session_id, *, status="completed", **tts):
    """One more run in the history of a project that was narrated before."""
    with studio.database.immediate_session() as session:
        last = session.scalar(
            select(m.GenerationRun)
            .where(m.GenerationRun.session_id == session_id)
            .order_by(m.GenerationRun.created_at.desc())
            .limit(1)
        )
        values = {
            column.name: getattr(last, column.name)
            for column in m.GenerationRun.__table__.columns
            if column.name not in {"id", "job_id", "output_generation_run_id"}
        }
        snapshot = {**last.settings_snapshot_json, "tts": tts}
        session.add(
            m.GenerationRun(
                **{
                    **values,
                    "sequence_number": last.sequence_number + 1,
                    "status": status,
                    "settings_snapshot_json": snapshot,
                    "created_at": last.created_at + timedelta(seconds=1),
                }
            )
        )


def test_only_finished_narrations_with_audio_cpp_decide(studio):
    studio.engine.models = [KOKORO, POCKET]
    first = studio.project()
    studio.choose(first, model=KOKORO, voice="bf_emma")
    studio.narrate(first)
    for _ in range(6):
        _add_run(studio, first, service="openai", model="gpt-4o-mini-tts", voice="alloy")
    _add_run(studio, first, status="queued", service="audio_cpp", model=POCKET, voice="alba")
    assert studio.narrate(studio.project()) == (KOKORO, "bf_emma")


def test_a_project_the_caller_may_not_see_does_not_decide(studio, monkeypatch):
    studio.engine.models = [KOKORO, POCKET]
    first = studio.project()
    studio.choose(first, model=KOKORO, voice="bf_emma")
    studio.narrate(first)
    second = studio.project()
    monkeypatch.setattr(
        installed_speech_model,
        "visible_session_ids_statement",
        lambda *_args: select(m.SessionRecord.id).where(m.SessionRecord.id == second),
    )
    assert studio.start(second).get_json()["error"]["code"] == "speech_voice_not_chosen"


def test_a_lost_answer_is_given_again_after_the_model_is_gone(studio):
    studio.engine.models = [KOKORO]
    session_id = studio.project()
    requests = [
        (f"/sessions/{session_id}/generation-admissions", {}, "narration-answer-0001"),
        ("/services/tts/audio_cpp/preview", {"text": "Hello."}, "audition-answer-0001"),
    ]
    first = [studio.post(path, body, **{"Idempotency-Key": key}) for path, body, key in requests]
    assert [response.status_code for response in first] == [202, 202]
    studio.engine.models = []
    again = [studio.post(path, body, **{"Idempotency-Key": key}) for path, body, key in requests]
    assert [response.status_code for response in again] == [202, 202]
    assert [response.get_json() for response in again] == [
        response.get_json() for response in first
    ]


def test_a_passage_made_again_from_an_earlier_run_is_not_refused_here(studio):
    """That run may name a speech service of its own."""
    studio.engine.models = []
    session_id = studio.project()
    settle = studio.services["generation"].keep_installed_model
    settle(session_id, generation_run_id="earlier")
    with pytest.raises(SpeechVoiceNotChosen):
        settle(session_id, generation_run_id="earlier", settings_source="current")


@pytest.mark.parametrize("service", [{"service": "audio_cpp"}, {}], ids=["named", "built-in"])
def test_the_audition_takes_the_model_of_the_workspace(studio, service):
    studio.engine.models = [KOKORO, POCKET]
    with studio.database.immediate_session() as session:
        workspace = initial_personal_workspace(session)
        session.add(
            m.WorkspaceSetting(
                workspace_id=getattr(workspace, "id", workspace),
                key="defaults.tts",
                value_json={**service, "model": POCKET, "voice": "alba"},
            )
        )
    assert studio.post("/services/tts/audio_cpp/preview", {"text": "Hello."}).status_code == 202
    studio.work()
    assert studio.engine.spoken[-1]["model"] == POCKET


def test_a_project_keeps_its_model_when_another_is_installed(studio):
    studio.engine.models = [KOKORO]
    session_id = studio.project()
    studio.narrate(session_id)
    studio.engine.models = [KOKORO, POCKET, BASE]
    assert studio.narrate(session_id, operation="regenerate")[0] == KOKORO


def test_a_saved_choice_stays_untouched(studio):
    studio.engine.models = [KOKORO, POCKET]
    session_id = studio.project()
    studio.choose(session_id, model=POCKET, voice="alba")
    assert studio.narrate(session_id) == (POCKET, "alba")
    assert studio.kept(session_id) is None


def test_a_passage_with_another_service_needs_no_choice(studio):
    studio.engine.models = [KOKORO, POCKET]
    session_id = studio.project()
    settle = studio.services["generation"].keep_installed_model
    settle(session_id, selected_segment_override={"tts": {"service": "openai"}})
    settle(session_id, run_override={"tts": {"model": POCKET}})
    settle(session_id, operation="rvc")
    with pytest.raises(SpeechVoiceNotChosen):
        settle(session_id, selected_segment_override={"tts": {"speed": 1.1}})


def test_a_named_model_that_is_not_installed_is_refused_by_name(studio):
    studio.engine.models = [KOKORO]
    session_id = studio.project()
    studio.choose(session_id, model=POCKET, voice="alba")
    assert studio.start(session_id).status_code == 202
    studio.work()
    assert {item["model"] for item in studio.engine.spoken} == {POCKET}
    status, message = studio.last_job()
    assert status == "failed"
    assert POCKET in message


def test_the_built_in_default_with_a_voice_stays_the_default(studio):
    """Qwen Base with a recording is a working default today, whatever is beside it."""
    studio.engine.models = [KOKORO, BASE]
    session_id = studio.project()
    studio.choose(session_id, voice="narrator")
    assert studio.start(session_id).status_code == 202
    assert studio.kept(session_id) is None
    with studio.database.session() as session:
        run = session.scalar(select(m.GenerationRun))
        assert run.settings_snapshot_json["tts"]["model"] == BASE
        assert run.settings_snapshot_json["tts"]["voice"] == "narrator"


def test_the_built_in_default_is_taken_when_it_is_the_only_one(studio):
    studio.engine.models = [BASE]
    session_id = studio.project()
    assert studio.start(session_id).status_code == 202
    assert studio.kept(session_id) is None


def test_a_silent_manager_changes_nothing(studio):
    studio.engine.models = [KOKORO]
    studio.manager_answers = False
    session_id = studio.project()
    assert studio.start(session_id).status_code == 202
    assert studio.kept(session_id) is None


def test_the_missing_default_leaves_the_list(studio):
    def service():
        response = studio.client.get("/api/v1/services/tts/audio_cpp")
        return response.get_json()["service"]

    studio.engine.models = [KOKORO]
    assert service()["models"] == [KOKORO]
    assert service()["default_model"] == KOKORO
    studio.engine.models = [KOKORO, POCKET]
    assert set(service()["models"]) == {KOKORO, POCKET}
    assert service()["default_model"] == ""
    studio.engine.models = [KOKORO, BASE]
    assert service()["default_model"] == BASE


def test_the_list_agrees_with_the_narration_after_a_look_at_the_server(studio):
    """Asking the running server for its models must not name the first one as the default."""

    def row(response):
        assert response.status_code == 200, response.get_json()
        rows = response.get_json()["services"]
        return next(item for item in rows if item["id"] == "audio_cpp")

    def refreshed():
        # Once as the server answers, once as the answer is remembered.
        return row(studio.post("/services/tts/refresh")), row(
            studio.client.get("/api/v1/services/tts")
        )

    studio.engine.models = [POCKET, KOKORO]
    for service in refreshed():
        assert service["catalogue"]["complete"] is True
        assert set(service["models"]) == {KOKORO, POCKET}
        assert (service["default_model"], service["default_voice"]) == ("", "")
    first = studio.project()
    studio.choose(first, model=KOKORO, voice="af_heart")
    studio.narrate(first)
    for service in refreshed():
        assert (service["default_model"], service["default_voice"]) == (KOKORO, "af_heart")


def test_the_audition_chooses_as_the_narration_does(studio):
    path = "/services/tts/audio_cpp/preview"
    studio.engine.models = [KOKORO, POCKET]
    before = studio.jobs()
    refused = studio.post(path, {"text": "Hello."})
    assert refused.status_code == 409
    assert refused.get_json()["error"]["message"].startswith("Choose a voice first")
    assert studio.jobs() == before
    studio.engine.models = [KOKORO]
    assert studio.post(path, {"text": "Hello."}).status_code == 202
    studio.work()
    assert studio.engine.spoken[-1]["model"] == KOKORO
    assert studio.engine.spoken[-1]["voice"] == "af_heart"


def test_the_audition_of_another_workspace_asks_no_manager(studio, monkeypatch):
    asked = []
    catalogue = studio.services["tts_catalogue"]
    monkeypatch.setattr(catalogue.manager_bridge, "inventory", lambda: asked.append(1) or {})
    monkeypatch.setattr(
        "pandrator.web.providers.tts_catalogue_service.credential_namespace",
        lambda *_args: SimpleNamespace(legacy_host_access=False),
    )
    assert catalogue.audition_model("audio_cpp", has_voice=False) is None
    assert asked == []


@pytest.mark.parametrize(
    ("options", "voice"),
    [({}, "Aiden"), ({"voice_id": "Vivian"}, None), ({"speaker": "Vivian"}, None)],
)
def test_custom_voice_speaks_as_somebody(options, voice):
    settings = {"service": "audio_cpp", "model": CUSTOM, "language": "en"}
    endpoint = dict(tts_handler.get_service_config(settings, "audio_cpp"))
    endpoint.pop("default_voices", None)
    request = tts_handler._build_audio_cpp_audio_payload(
        "Hello.", {**settings, "audio_cpp_options": options}, endpoint
    )
    assert request.get("voice") == voice
    assert options.items() <= request["options"].items()


def test_the_choice_is_not_a_setting_people_see(studio):
    studio.engine.models = [KOKORO]
    session_id = studio.project()
    studio.narrate(session_id)
    settings = studio.client.get(f"/api/v1/sessions/{session_id}/settings/tts").get_json()
    assert not settings["override"].get("model")
    with studio.database.session() as session:
        assert initial_personal_workspace(session)
        assert not session.scalars(select(m.WorkspaceSetting)).all()


def _dub(studio, source="en", target="de"):
    """A project with subtitles in one language that is to speak another."""
    session_id = studio.post(
        "/sessions",
        {
            "name": f"Dub {uuid4()}",
            "workflow_kind": "voiceover",
            "source_language": source,
            "target_language": target,
            "included_stages": ["translate", "generate_audio"],
        },
    ).get_json()["id"]
    captions = b"1\n00:00:01,000 --> 00:00:03,000\nA short sentence.\n"
    upload = studio.client.post(
        "/api/v1/uploads",
        data={"session_id": session_id, "file": (io.BytesIO(captions), "a.srt")},
        headers=studio.headers,
    )
    assert upload.status_code == 201, upload.get_json()
    return session_id


def _defaults(studio, **tts):
    with studio.database.immediate_session() as session:
        workspace_id = initial_personal_workspace(session).id
        session.merge(
            m.WorkspaceSetting(
                workspace_id=workspace_id, key="defaults.tts", value_json=tts, revision=1
            )
        )


def test_a_dub_asks_about_a_voice_taken_over_from_the_defaults(studio):
    route = {
        "service": "vertex_ai",
        "model": "gemini-2.5-flash-preview-tts",
        "voice": "Algenib",
    }
    _defaults(studio, **route)
    session_id = _dub(studio)
    path = f"/sessions/{session_id}/stages/generate_audio/run"

    asked = studio.post(path, {"ask_about_voice": True})
    assert asked.status_code == 409, asked.get_json()
    error = asked.get_json()["error"]
    assert error["code"] == "speech_voice_not_confirmed"
    assert error["details"]["language"] == "de"
    assert error["details"]["route"]["voice"] == "Algenib"
    assert studio.jobs() == 0

    # Only the pages can put a question; an assistant reads a warning in its plan.
    assert studio.post(path).status_code == 202

    kept = _dub(studio)
    studio.choose(kept, **route)
    answer = studio.post(f"/sessions/{kept}/stages/generate_audio/run", {"ask_about_voice": True})
    assert answer.status_code == 202, answer.get_json()


@pytest.mark.parametrize("dub", [{"target": "en"}, {"target": "en-GB"}])
def test_a_narration_in_its_own_language_asks_nothing(studio, dub):
    _defaults(studio, service="vertex_ai", model="gemini-2.5-flash-preview-tts", voice="Algenib")
    session_id = studio.post(
        "/sessions",
        {
            "name": "Same",
            "workflow_kind": "voiceover",
            "source_language": "en",
            **{"target_language": dub["target"]},
        },
    ).get_json()["id"]
    captions = b"1\n00:00:01,000 --> 00:00:03,000\nA short sentence.\n"
    studio.client.post(
        "/api/v1/uploads",
        data={"session_id": session_id, "file": (io.BytesIO(captions), "a.srt")},
        headers=studio.headers,
    )
    answer = studio.post(
        f"/sessions/{session_id}/stages/generate_audio/run", {"ask_about_voice": True}
    )
    assert answer.get_json().get("error", {}).get("code") != "speech_voice_not_confirmed"


def test_a_voice_chosen_for_this_run_is_not_asked_about(studio):
    route = {
        "service": "vertex_ai",
        "model": "gemini-2.5-flash-preview-tts",
        "voice": "Algenib",
    }
    _defaults(studio, **route)
    path = f"/sessions/{_dub(studio)}/stages/generate_audio/run"

    answer = studio.post(path, {"ask_about_voice": True, "tts": route})

    assert answer.status_code == 202, answer.get_json()


def test_a_narration_with_an_unset_source_language_asks_nothing(studio):
    _defaults(studio, service="vertex_ai", model="gemini-2.5-flash-preview-tts", voice="Algenib")
    session_id = studio.post(
        "/sessions",
        {"name": "Auto", "workflow_kind": "voiceover", "source_language": "auto"},
    ).get_json()["id"]
    captions = b"1\n00:00:01,000 --> 00:00:03,000\nA short sentence.\n"
    studio.client.post(
        "/api/v1/uploads",
        data={"session_id": session_id, "file": (io.BytesIO(captions), "a.srt")},
        headers=studio.headers,
    )
    answer = studio.post(
        f"/sessions/{session_id}/stages/generate_audio/run", {"ask_about_voice": True}
    )
    assert answer.get_json().get("error", {}).get("code") != "speech_voice_not_confirmed"
