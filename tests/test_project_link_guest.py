"""What a guest with a "Manage project" link does with somebody else's services and voices.

The app, its queue and its worker are real. The speech services are one
stand-in on a free port, which notes the address, the key and the request.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import socket
import struct
import wave
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest

from pandrator.logic.tts_service_catalogue import AUDIO_CPP_DEFAULT_MODEL as BASE
from pandrator.web.accounts.auth_models import BrowserAuthSession
from pandrator.web.accounts.execution_actor import UserActor, execution_actor_scope
from pandrator.web.accounts.models import Workspace
from pandrator.web.db import models as m
from pandrator.web.projects.speech_reference_models import ProjectSpeechReference
from pandrator.web.settings.guest_choices import require_guest_recognition
from pandrator.web.settings.project_choices import (
    SERVICES_STAY,
    VOICES_STAY,
    ProjectChoiceDenied,
    refused_choices,
)
from tests.test_first_narration_model import Studio, engine  # noqa: F401

OWNER_KEY = "sk-owner-paid-key"
HYBRID = "pocket_tts_english_q8_0"
RECORDING_ROLES = {"speech_reference_audio", "speech_input"}


def recording(tone: int) -> bytes:
    """Three seconds of a tone of its own, so that two voices never share their bytes."""
    body = io.BytesIO()
    with wave.open(body, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16000)
        output.writeframes(
            b"".join(
                struct.pack("<h", int(8000 * math.sin(index * tone / 2546)))
                for index in range(48000)
            )
        )
    return body.getvalue()


class Guest:
    def __init__(self, client, link_id, csrf):
        self.client = client
        self.link_id = link_id
        self.headers = {"X-Pandrator-Project-Link": link_id, "X-CSRF-Token": csrf}

    def __call__(self, method, path, body=None, *, query=None, data=None, **headers):
        named = {key.replace("_", "-"): value for key, value in headers.items()}
        options = {"json": body} if data is None else {"data": data}
        if data is not None:
            options["content_type"] = "application/json"
        return self.client.open(
            f"/api/v1{path}",
            method=method,
            query_string=query,
            headers={**self.headers, "Idempotency-Key": f"guest-{uuid4().hex}", **named},
            **(options if body is not None or data is not None else {}),
        )

    def patch(self, session_id, section, value):
        path = f"/sessions/{session_id}/settings/{section}"
        revision = self("GET", path).get_json()["revision"]
        return self("PATCH", path, {"value": value}, If_Match=str(revision))


class House(Studio):
    """The owner's computer: voices, services and links to a project."""

    def own(self, method, path, body=None, **headers):
        named = {key.replace("_", "-"): value for key, value in headers.items()}
        return self.client.open(
            f"/api/v1{path}",
            method=method,
            json=body,
            headers={**self.headers, "Idempotency-Key": f"owner-{uuid4().hex}", **named},
        )

    def voice(self, name, words, tone):
        paths, artifacts = self.services["paths"], self.services["services"].artifacts
        file = paths.artifacts / f"voice-{name}.wav"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(recording(tone))
        with self.database.session() as session:
            workspace = session.query(Workspace).filter_by(kind="personal").first().id
        artifact = artifacts.register(
            file, kind="audio", role="voice.sample", workspace_id=workspace
        )
        ready = {"status": "ready", "voice_id": name}
        providers = {
            "audio_cpp": {"resource_kind": "linked_reference", **ready},
            "xtts": ready,
            "kobold_qwen": ready,
        }
        with self.database.immediate_session() as session:
            voice = m.Voice(
                workspace_id=workspace,
                name=name,
                language="en",
                metadata_json={"providers": providers},
            )
            session.add(voice)
            session.flush()
            session.add(
                m.VoiceSample(
                    workspace_id=workspace,
                    voice_id=voice.id,
                    artifact_id=artifact.id,
                    transcript=words,
                    transcript_language="en",
                    transcript_reviewed=True,
                )
            )
            return voice.id

    def book(self, *texts, **tts):
        made = self.post(
            "/sessions",
            {"name": f"Book {uuid4()}", "workflow_kind": "audiobook", "source_language": "en"},
        )
        session_id = made.get_json()["id"]
        self.services["generation"].create_plan(
            session_id,
            source_revision_id=None,
            settings={},
            segments=[{"text": text} for text in texts or ("A short sentence.",)],
        )
        self.choose(session_id, **tts)
        return session_id

    def paid_service(self, address=None):
        """A connection of the owner's, with a key and an address of its own."""
        profile = {
            "id": "paid",
            "name": "Paid speech",
            "enabled": True,
            "provider": "openai",
            "adapter": "openai_compatible",
            "api_base": address or f"{self.engine.url}/paid/v1",
            "connection_mode": "external",
            "models": ["paid-hd", "paid-small"],
            "voices": ["alloy", "nova"],
            "default_model": "paid-small",
            "secret_ref": "db:tts:paid",
            "settings": {},
        }
        with self.database.immediate_session() as session:
            workspace = session.query(Workspace).filter_by(kind="personal").first().id
            session.add(
                m.StoredCredential(
                    workspace_id=workspace, key="tts:paid", label="Paid", secret_value=OWNER_KEY
                )
            )
            session.add(
                m.WorkspaceSetting(
                    workspace_id=workspace,
                    key="services.tts",
                    value_json={"provider_configs": [profile]},
                )
            )

    def settings(self, session_id, section="tts"):
        return self.own("GET", f"/sessions/{session_id}/settings/{section}").get_json()

    def link(self, session_id):
        with self.database.session() as session:
            project_id = session.get(m.SessionRecord, session_id).project_id
        sharing = self.own("GET", "/admin/public-sharing").get_json()
        if not sharing.get("enabled"):
            answer = self.own(
                "PUT",
                "/admin/public-sharing",
                {
                    "enabled": True,
                    "public_origin": "http://localhost",
                    "expected_revision": sharing.get("revision", 0),
                },
            )
            assert answer.status_code == 200, answer.get_json()
        made = self.own(
            "POST",
            f"/projects/{project_id}/links",
            {
                "label": "A guest",
                "mode": "manage_project",
                "expires_in_days": 7,
                "request_key": str(uuid4()),
            },
        ).get_json()
        link_id = made["link"]["id"]
        client = self.client.application.test_client()
        opened = client.post(
            f"/api/v1/public-links/{link_id}/redeem",
            json={"token": parse_qs(urlsplit(made["url"]).fragment)["token"][0]},
            headers={"Origin": "http://localhost"},
        )
        assert opened.status_code == 200, opened.get_json()
        return Guest(client, link_id, opened.get_json()["csrf_token"])

    def artifacts(self, session_id, *roles):
        with self.database.session() as session:
            return [
                item.id
                for item in session.query(m.Artifact).filter_by(session_id=session_id)
                if item.role in roles
            ]


@pytest.fixture
def house(tmp_path, engine, monkeypatch):  # noqa: F811
    def speak(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.spoken.append(
            {"_path": self.path, "_key": self.headers.get("Authorization"), **payload}
        )
        self.answer(200, recording(440), "audio/wav")

    engine.do_POST = speak
    engine.models = [BASE]
    result = House(tmp_path, engine, monkeypatch)
    yield result
    result.services["tts_catalogue"].close()
    result.services["tts_catalogue"].providers.close()
    result.database.dispose()


@pytest.fixture
def cloned(house):
    """A project that speaks with AuntVoice, beside a GrandmaVoice in the library."""
    aunt = house.voice("AuntVoice", "The words of aunt.", 440)
    grandma = house.voice("GrandmaVoice", "The words of grandma.", 660)
    session_id = house.project()
    house.choose(session_id, service="audio_cpp", model=BASE, voice="AuntVoice")
    return SimpleNamespace(
        house=house,
        session_id=session_id,
        guest=house.link(session_id),
        aunt=aunt,
        grandma=grandma,
    )


def test_a_guest_speaks_with_the_voice_and_gets_no_recording_of_it(cloned):
    house, guest, session_id = cloned.house, cloned.guest, cloned.session_id
    [kept] = house.artifacts(session_id, "speech_reference_audio")
    [words] = house.artifacts(session_id, "speech_input")
    # The owner listened to the kept copy, which leaves a picture of it behind.
    assert house.own("POST", f"/artifacts/{kept}/waveform").status_code in (200, 202)
    house.work()
    [peaks] = house.artifacts(session_id, "waveform_peaks")
    # And to a preview, and to a preview of that preview.
    previews = []
    for source in (kept, None):
        asked = house.own("POST", f"/artifacts/{source or previews[-1]}/audio-preview")
        assert asked.status_code in (200, 202), asked.get_json()
        house.work()
        previews += [
            item
            for item in house.artifacts(session_id, "source_audio_preview")
            if item not in previews
        ]
    assert len(previews) == 2

    started = guest("POST", f"/sessions/{session_id}/generation-runs", {})
    assert started.status_code == 202, started.get_json()
    house.work()
    assert house.last_job() == ("succeeded", None)
    assert house.engine.spoken[-1]["reference_text"] == "The words of aunt."
    [take] = [
        item["artifact_id"]
        for segment in guest("GET", f"/sessions/{session_id}/generation-segments").get_json()[
            "items"
        ]
        for item in segment["takes"]
        if item["is_active"]
    ]

    def roles(ask):
        page = ask("GET", f"/artifacts?session_id={session_id}").get_json()["items"]
        family = ask("GET", f"/artifacts/{take}/context").get_json()
        return {item["role"] for item in [*page, *family["parents"], *family["children"]]}

    assert roles(house.own) >= RECORDING_ROLES
    assert not roles(guest) & (RECORDING_ROLES | {"waveform_peaks"})
    for artifact_id in (kept, words, peaks, *previews):
        assert house.own("GET", f"/artifacts/{artifact_id}/content").status_code == 200
        assert house.own("GET", f"/artifacts/{artifact_id}/context").status_code == 200
        for method, path in (
            ("GET", "content"),
            ("GET", "context"),
            ("GET", "waveform"),
            ("POST", "waveform"),
            ("GET", "audio-preview"),
            ("POST", "audio-preview"),
            ("GET", "video-preview"),
            ("GET", "optimization-review"),
        ):
            answer = guest(
                method, f"/artifacts/{artifact_id}/{path}", {} if method == "POST" else None
            )
            assert answer.status_code in (403, 404), (path, answer.get_json())
        reused = guest(
            "POST", f"/sessions/{session_id}/sources/reuse", {"artifact_id": artifact_id}
        )
        assert reused.status_code in (403, 404), reused.get_json()
    # What a guest made is there to hear.
    assert guest("GET", f"/artifacts/{take}/content").status_code == 200


def refused(answer, sentence):
    """The refusal of a choice that stays with the owner."""
    body = answer.get_json()
    assert answer.status_code == 403, body
    assert (body["error"]["code"], body["error"]["message"]) == ("project_choice_denied", sentence)


def passages(ask, session_id):
    return ask("GET", f"/sessions/{session_id}/generation-segments").get_json()["items"]


@pytest.mark.parametrize("service", ["audio.cpp with a cloned voice", "a service with a key"])
def test_a_guest_who_changes_nothing_records_the_project_and_exports_it(house, service):
    house.paid_service()
    if service.startswith("audio.cpp"):
        house.voice("AuntVoice", "The words of aunt.", 440)
        chosen = {"service": "audio_cpp", "model": BASE, "voice": "AuntVoice"}
        name = "audio.cpp"
    else:
        chosen = {"service": "paid", "model": "paid-hd", "voice": "nova"}
        name = "Custom"
    session_id = house.book("The first sentence.", "The second one.", **chosen)
    guest = house.link(session_id)

    # The pages save what they show, and name the service by its id or by its label.
    settings = guest("GET", f"/sessions/{session_id}/settings/tts").get_json()
    saved = guest(
        "PUT",
        f"/sessions/{session_id}/settings/tts",
        {"value": {**settings["override"], "speed": 1.1}},
        If_Match=str(settings["revision"]),
    )
    assert saved.status_code == 200, saved.get_json()
    again = {**chosen, "service": name}
    if name == "Custom":
        again["openai_audio_endpoint"] = "paid"
    for body in ({}, {"run_override": {"tts": chosen}}, {"run_override": {"tts": again}}):
        looked = guest("POST", f"/sessions/{session_id}/generation-runs/preview", body)
        assert looked.status_code == 200, looked.get_json()

    started = guest(
        "POST", f"/sessions/{session_id}/generation-runs", {"run_override": {"tts": again}}
    )
    assert started.status_code == 202, started.get_json()
    house.work()
    assert house.last_job() == ("succeeded", None)
    spoken = house.engine.spoken
    assert [item["input"] for item in spoken] == ["The first sentence.", "The second one."]
    if name == "Custom":
        assert {(item["model"], item["voice"]) for item in spoken} == {("paid-hd", "nova")}
        assert {item["_key"] for item in spoken} == {f"Bearer {OWNER_KEY}"}
    else:
        assert {item["reference_text"] for item in spoken} == {"The words of aunt."}
    assert all(house.sounds(item) for item in passages(guest, session_id))

    exported = guest("POST", f"/sessions/{session_id}/output-assemblies", {})
    assert exported.status_code == 202, exported.get_json()
    house.work()
    assert house.last_job() == ("succeeded", None)
    latest = guest("GET", f"/sessions/{session_id}/output-assemblies/latest").get_json()["item"]
    sound = guest("GET", f"/artifacts/{latest['artifact_id']}/content")
    assert sound.status_code == 200 and len(sound.data) > 1000


ELSEWHERE = [
    {"service": "paid", "model": "paid-hd", "voice": "alloy"},
    {"service": "Custom", "openai_audio_endpoint": "paid"},
    {"service_id": "paid"},
    {"service": "openai", "model": "gpt-4o-mini-tts", "voice": "alloy"},
    {"service": "XTTS", "voice": "GrandmaVoice"},
    {"service": ""},
    {"model": "qwen3_tts_0_6b_base_q8_0"},
    {"xtts_model": "qwen3_tts_0_6b_base_q8_0"},
    {"openai_audio_endpoint": "paid"},
]


def test_a_guest_keeps_to_the_speech_service_and_model_of_the_project(cloned):
    house, guest, session_id = cloned.house, cloned.guest, cloned.session_id
    house.paid_service()
    before = house.settings(session_id)

    def requests(value):
        named = {"tts": value}
        stage = {"stage_settings": {"generate_audio": value}}
        yield "patch", guest.patch(session_id, "tts", value)
        yield (
            "put",
            guest(
                "PUT",
                f"/sessions/{session_id}/settings/tts",
                {"value": {**before["override"], **value}},
                If_Match=str(before["revision"]),
            ),
        )
        bodies = [
            ("generation-runs", {"run_override": named}),
            ("generation-runs", {"run_override": {}, "selected_segment_override": named}),
            ("generation-runs/preview", {"run_override": named}),
            ("generation-admissions", {"run_override": named}),
            ("output-assemblies", {"run_override": named}),
            ("generation-plan", {"segments": [{"text": "New."}], "settings": named}),
            ("workflow-plans", {"target_stage": "generate_audio", "overrides": named}),
            ("workflow-plans", {"target_stage": "generate_audio", "overrides": stage}),
            ("settings/resolve", {"sections": ["tts"], "overrides": named}),
            ("stages/generate_audio/run", stage),
            ("stages/generate_audio/run", value),
        ]
        for path, body in bodies:
            yield path, guest("POST", f"/sessions/{session_id}/{path}", body)

    for value in ELSEWHERE:
        for place, answer in requests(value):
            assert answer.status_code == 403, (value, place, answer.get_json())
            # A field of a connection has a refusal of its own.
            if not (value == {"service_id": "paid"} and place in ("patch", "put")):
                refused(answer, SERVICES_STAY)
    assert house.settings(session_id) == before
    house.work()
    assert house.engine.spoken == []


def test_a_guest_keeps_to_the_other_services_and_models_of_the_project(cloned):
    house, guest, session_id = cloned.house, cloned.guest, cloned.session_id
    text = house.services["paths"].artifacts / "source.txt"
    text.write_text("A short sentence.", encoding="utf-8")
    source = house.services["services"].artifacts.register(
        text, kind="document", role="source", session_id=session_id
    )
    [passage] = passages(guest, session_id)
    revision = guest("GET", f"/sessions/{session_id}/generation-segments").get_json()[
        "active_plan_revision_id"
    ]
    model = {"model_name": "anthropic/claude-opus-5-6"}
    for section, value in (
        ("correction", model),
        ("translation", model),
        ("translation", {"backend": "deepl"}),
        ("source_cleaning", model),
        ("text", {"tts_optimization_model": model["model_name"]}),
        ("stt", {"stt_engine": "azure_mai_transcribe_2"}),
        ("stt", {"stt_engine": "whisper"}),
    ):
        refused(guest.patch(session_id, section, value), SERVICES_STAY)
    # There is one search service, so that another is refused to everybody.
    another = guest.patch(session_id, "correction", {"web_research_provider": "tavily"})
    assert another.status_code == 422, another.get_json()
    # An empty name and "default" both leave the choice to the workspace.
    for section in ("correction", "translation"):
        kept = guest.patch(session_id, section, {"model_name": "default", "instructions": "Short."})
        assert kept.status_code == 200, kept.get_json()
    for path, body in (
        ("stages/correct/run", model),
        ("stages/correct/run", {"correction_model": model["model_name"]}),
        ("stages/translate/run", {"translation_backend": "deepl"}),
        ("stages/transcribe/run", {"stt_backend": "azure_mai_transcribe_2"}),
        ("stages/generate_audio/run", {"stage_settings": {"translate": model}}),
        ("stages/optimize_tts/run", model),
        ("workflow-plans", {"target_stage": "translate", "overrides": model}),
        ("agent-runs", {"source_artifact_id": source.id, "settings": model}),
        ("media-edit/propose", {"revision": 1, "instructions": "x", "model": model["model_name"]}),
        (
            "performance-plans",
            {"expected_plan_revision_id": revision, "mode": "llm", **model},
        ),
        ("speech-optimization-dispatch-runs", {"tts_service": "paid"}),
        ("transcription-readiness", {"settings": {"stt_engine": "azure_mai_transcribe_2"}}),
    ):
        refused(guest("POST", f"/sessions/{session_id}/{path}", body), SERVICES_STAY)
    drafted = guest(
        "POST",
        f"/sessions/{session_id}/performance-plans",
        {"expected_plan_revision_id": revision, "mode": "manual"},
    )
    assert drafted.status_code == 201, drafted.get_json()
    for value in ({"service": "openai"}, {"model": "gpt-4o-mini-tts"}):
        refused(
            guest(
                "POST",
                f"/sessions/{session_id}/performance-plans/{drafted.get_json()['id']}/preview",
                {"segment_id": passage["id"], **value},
            ),
            SERVICES_STAY,
        )


def controls(ask, session_id, **cast):
    path = f"/sessions/{session_id}/generation-controls"
    held = ask("GET", path).get_json()
    return ask("PUT", path, {"expected_revision": held["revision"], "cast": cast})


def voice_requests(guest, session_id, passage, name, voice_id):
    """Every place where a guest may ask for a voice."""
    base = f"/sessions/{session_id}"
    markup = (
        f'<segment id="{passage["id"]}"><span voice="{name}">{passage["text"]}</span></segment>'
    )
    change = {
        "revision_id": passage["revision_id"],
        "segment_id": passage["id"],
        "expected_segment_revision": passage["revision"],
        "start": 0,
        "end": len(passage["text"]),
        "voice": name,
        "enable_casting": True,
    }
    revision = {"If_Match": str(passage["revision"])}
    yield "settings", guest.patch(session_id, "tts", {"voice": name})
    yield "speaker", guest.patch(session_id, "tts", {"speaker": name})
    for key, value in (("voice", name), ("voice_id", voice_id)):
        yield (
            f"run {key}",
            guest("POST", f"{base}/generation-runs", {"run_override": {"tts": {key: value}}}),
        )
        yield (
            f"passage {key}",
            guest("PATCH", f"/generation-segments/{passage['id']}", {key: value}, **revision),
        )
        yield (
            f"passages {key}",
            guest(
                "PATCH",
                f"{base}/generation-segments",
                {
                    "updates": [
                        {
                            "id": passage["id"],
                            "revision": passage["revision"],
                            "changes": {key: value},
                        }
                    ]
                },
            ),
        )
        yield (
            f"plan {key}",
            guest("POST", f"{base}/generation-plan", {"segments": [{"text": "New.", key: value}]}),
        )
        yield f"cast {key}", controls(guest, session_id, narrator={key: value})
    yield "stage", guest("POST", f"{base}/stages/generate_audio/run", {"voice": name})
    yield "selection", guest("POST", f"{base}/speech-plan/selection-preview", change)
    yield (
        "selections",
        guest("POST", f"{base}/speech-plan/selection-batch-preview", {"changes": [change]}),
    )
    drafted = guest(
        "POST",
        f"{base}/performance-plans",
        {"expected_plan_revision_id": passage["revision_id"], "mode": "manual"},
    ).get_json()
    yield (
        "markup",
        guest(
            "PATCH",
            f"{base}/performance-plans/{drafted['id']}",
            {
                "expected_version": drafted["version"],
                "items": [{"segment_id": passage["id"], "speech_xml": markup}],
            },
        ),
    )
    yield "conversion", guest.patch(session_id, "rvc", {"enabled": True, "model": name})
    yield (
        "conversion of a run",
        guest("POST", f"{base}/generation-runs", {"run_override": {"rvc": {"model": name}}}),
    )


def test_a_guest_has_the_voices_of_the_project_and_learns_of_no_other(cloned):
    house, guest, session_id = cloned.house, cloned.guest, cloned.session_id
    page = guest("GET", f"/sessions/{session_id}/generation-segments").get_json()
    passage = {**page["items"][0], "revision_id": page["active_plan_revision_id"]}
    before = house.settings(session_id)
    answers = {
        name: list(voice_requests(guest, session_id, passage, name, voice_id))
        for name, voice_id in (
            ("GrandmaVoice", cloned.grandma),
            ("NobodysVoice", str(uuid4())),
        )
    }
    for known, unknown in zip(*answers.values(), strict=True):
        for place, answer in (known, unknown):
            assert answer.status_code == 403, (place, answer.get_json())
            refused(answer, VOICES_STAY)
        assert known[1].get_json()["error"]["details"] == unknown[1].get_json()["error"]["details"]
    assert house.settings(session_id) == before

    # The owner's next recording speaks with the voice the owner chose.
    assert guest.patch(session_id, "tts", {"casting_enabled": True}).status_code == 200
    started = house.own("POST", f"/sessions/{session_id}/generation-runs", {})
    assert started.status_code == 202, started.get_json()
    house.work()
    assert house.last_job() == ("succeeded", None)
    assert {item["reference_text"] for item in house.engine.spoken} == {"The words of aunt."}


def test_a_guest_gives_a_passage_and_the_cast_the_voice_of_the_project(cloned):
    house, guest, session_id = cloned.house, cloned.guest, cloned.session_id
    [passage] = passages(guest, session_id)
    chosen = guest(
        "PATCH",
        f"/generation-segments/{passage['id']}",
        {"voice": "AuntVoice"},
        If_Match=str(passage["revision"]),
    )
    assert chosen.status_code == 200, chosen.get_json()
    cast = controls(guest, session_id, narrator={"voice": "AuntVoice", "service": "audio.cpp"})
    assert cast.status_code == 200, cast.get_json()
    assert guest.patch(session_id, "tts", {"casting_enabled": True}).status_code == 200
    started = guest("POST", f"/sessions/{session_id}/generation-runs", {})
    assert started.status_code == 202, started.get_json()
    house.work()
    assert house.last_job() == ("succeeded", None)
    assert {item["reference_text"] for item in house.engine.spoken} == {"The words of aunt."}


def test_a_guest_keeps_the_cast_of_the_owner(cloned):
    house, guest, session_id = cloned.house, cloned.guest, cloned.session_id
    owner_cast = {"narrator": {"voice_id": cloned.grandma, "service": "audio_cpp", "model": BASE}}
    made = controls(house.own, session_id, **owner_cast)
    assert made.status_code == 200, made.get_json()
    kept = controls(guest, session_id, **owner_cast)
    assert kept.status_code == 200, kept.get_json()
    moved = controls(
        guest, session_id, **owner_cast, categories={"female": {"voice_id": cloned.grandma}}
    )
    assert moved.status_code == 200, moved.get_json()
    for binding in ({"service": "openai"}, {"model": "qwen3_tts_0_6b_base_q8_0"}):
        refused(
            controls(guest, session_id, narrator={"voice": "AuntVoice", **binding}), SERVICES_STAY
        )
    assert guest.patch(session_id, "tts", {"casting_enabled": True}).status_code == 200
    started = guest("POST", f"/sessions/{session_id}/generation-runs", {})
    assert started.status_code == 202, started.get_json()
    house.work()
    assert house.last_job() == ("succeeded", None)
    assert {item["reference_text"] for item in house.engine.spoken} == {"The words of grandma."}


@pytest.mark.parametrize("built_in", ["alba", ""])
def test_the_copy_of_the_voice_is_there_when_a_guest_comes_back_to_it(house, built_in):
    house.engine.models = [HYBRID]
    house.voice("AuntVoice", "The words of aunt.", 440)
    session_id = house.book(service="audio_cpp", model=HYBRID, voice="AuntVoice")
    guest = house.link(session_id)

    def heard():
        house.engine.spoken.clear()
        started = guest("POST", f"/sessions/{session_id}/generation-runs", {})
        assert started.status_code == 202, started.get_json()
        house.work()
        assert house.last_job() == ("succeeded", None)
        [spoken] = house.engine.spoken
        return spoken.get("voice"), "voice_ref" in spoken

    changed = guest.patch(session_id, "tts", {"voice": built_in})
    assert changed.status_code == 200, changed.get_json()
    if built_in:
        assert heard() == (built_in, False)
    back = guest.patch(session_id, "tts", {"voice": "AuntVoice"})
    assert back.status_code == 200, back.get_json()
    assert heard()[1]


def test_a_guest_picks_among_the_voices_built_into_the_model(house):
    house.paid_service()
    session_id = house.book(service="paid", model="paid-hd", voice="nova")
    guest = house.link(session_id)
    assert guest.patch(session_id, "tts", {"voice": "alloy"}).status_code == 200
    refused(guest.patch(session_id, "tts", {"voice": "GrandmaVoice"}), VOICES_STAY)
    listed = guest("GET", f"/public-links/{guest.link_id}/services/tts?session_id={session_id}")
    service = listed.get_json()["services"][0]
    assert {"alloy", "nova"} <= set(service["voice_catalogues"]["paid-hd"])
    started = guest("POST", f"/sessions/{session_id}/generation-runs", {})
    assert started.status_code == 202, started.get_json()
    house.work()
    assert [item["voice"] for item in house.engine.spoken] == ["alloy"]


def test_text_that_comes_back_from_an_assistant_names_no_voice_of_the_library(cloned):
    house = cloned.house
    session_id = house.book(service="audio_cpp", model=BASE, voice="AuntVoice")
    guest = house.link(session_id)
    text = house.services["paths"].artifacts / "clean.txt"
    text.write_text("A short sentence.", encoding="utf-8")
    source = house.services["services"].artifacts.register(
        text, kind="document", role="clean_text", session_id=session_id
    )
    run = guest(
        "POST",
        f"/sessions/{session_id}/speech-optimization-dispatch-runs",
        {"source_artifact_id": source.id, "tts_service": "audio.cpp"},
    )
    assert run.status_code == 201, run.get_json()
    claim = guest(
        "POST", f"/speech-optimization-dispatch-runs/{run.get_json()['id']}/claim", {}
    ).get_json()

    def submit(voice):
        words = "A short sentence."
        return guest(
            "POST",
            f"/speech-optimization-dispatch-batches/{claim['batch_id']}/submit",
            {
                "lease_token": claim["lease_token"],
                "result": {
                    "kind": "speech_optimization",
                    "items": [
                        {
                            "unit_id": 1,
                            "text": words,
                            "speech_xml": (
                                f'<segment id="1"><span voice="{voice}">{words}</span></segment>'
                            ),
                        }
                    ],
                },
            },
        )

    refused(submit("GrandmaVoice"), VOICES_STAY)
    refused(submit("NobodysVoice"), VOICES_STAY)
    accepted = submit("AuntVoice")
    assert accepted.status_code in (200, 202), accepted.get_json()


@pytest.mark.parametrize(
    ("engine_of_project", "allowed", "denied"),
    [
        ("auto", ["whisper", "qwen3"], ["azure_mai_transcribe_2"]),
        ("whisper", ["whisper"], ["moss"]),
        ("azure_mai_transcribe_2", ["azure_mai_transcribe_2"], ["whisper"]),
    ],
)
def test_a_second_hearing_takes_the_recogniser_of_the_project(
    cloned, engine_of_project, allowed, denied
):
    house, session_id = cloned.house, cloned.session_id
    revision = house.settings(session_id, "stt")["revision"]
    chosen = house.own(
        "PATCH",
        f"/sessions/{session_id}/settings/stt",
        {"value": {"stt_engine": engine_of_project}},
        If_Match=str(revision),
    )
    assert chosen.status_code == 200, chosen.get_json()

    def ask(**values):
        with house.database.session() as session:
            link = session.query(BrowserAuthSession).filter_by(principal_kind="project_link").one()
            actor = UserActor(
                user_id=link.user_id,
                auth_revision=link.auth_revision,
                subject=link.subject,
                principal_kind="project_link",
                scopes=frozenset(link.scopes_json),
                browser_session_id=link.id,
            )
            with execution_actor_scope(actor):
                require_guest_recognition(house.database, session, session_id, values)

    offered = cloned.guest("GET", f"/subtitle-evidence/routes?session_id={session_id}")
    assert offered.status_code == 200, offered.get_json()
    names = {route["route"] for route in offered.get_json()["routes"]}
    assert set(allowed) <= names and not names & {*denied, "audio_llm"}

    ask(routes=allowed)
    for values in (
        {"routes": denied},
        {"routes": ["audio_llm"]},
        {"routes": ["audio_llm"], "audio_model_ids": ["one"]},
    ):
        with pytest.raises(ProjectChoiceDenied, match="services and models chosen"):
            ask(**values)


def test_an_answer_to_a_guest_names_no_address_account_or_folder(house, tmp_path):
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
    house.paid_service(f"http://127.0.0.1:{port}/v1")
    session_id = house.book(service="paid", model="paid-hd", voice="nova")
    uploaded = house.client.post(
        "/api/v1/uploads",
        data={"session_id": session_id, "file": (io.BytesIO(b"A short sentence."), "book.txt")},
        headers=house.headers,
    )
    assert uploaded.status_code == 201, uploaded.get_json()
    guest = house.link(session_id)
    base = f"/sessions/{session_id}"
    answers = [
        guest("POST", f"{base}/workflow-plans", {"target_stage": "generate_audio"}),
        guest("POST", f"{base}/stages/generate_audio/run", {}),
        guest("POST", f"{base}/generation-runs", {}),
    ]
    house.work()
    jobs = {item["kind"]: item for item in guest("GET", "/jobs").get_json()["items"]}
    failed = jobs["generation.run"]
    paths = [
        "/jobs",
        *(f"/jobs/{item['id']}{part}" for item in jobs.values() for part in ("", "/logs")),
        *(f"/work/{item['id']}{part}" for item in jobs.values() for part in ("", "/events")),
        "/events/snapshot",
        f"{base}/sources",
        f"{base}/workflow",
        f"{base}/generation-runs",
        f"/generation-runs/{failed['generation_run_id']}",
        f"/generation-operations/{failed['id']}",
    ]
    # As the answers write it: a Windows folder has its strokes doubled there.
    folder = json.dumps(str(tmp_path))[1:-1]
    details = (f":{port}", f"port={port}", "127.0.0.1", "db:tts:paid", folder, "Traceback")
    answers.extend(guest("GET", path) for path in paths)
    for answer in answers:
        assert answer.status_code < 300, (answer.request.path, answer.get_json())
        text = answer.get_data(as_text=True)
        assert not [item for item in details if item in text], (answer.request.path, text)

    # The owner still sees them, and the guest reads what went wrong with which service.
    owners = "".join(house.own("GET", path).get_data(as_text=True) for path in paths)
    assert [item for item in details if item not in owners] in ([], [f"port={port}"], [f":{port}"])
    assert failed["status"] == "failed"
    assert len(failed["error_message"]) > 20
    [source] = guest("GET", f"{base}/sources").get_json()["items"]
    assert source["display_name"] == "book.txt" and source["path"] is None
    plan = answers[0].get_json()
    assert [(item["provider"], item["base_url"]) for item in plan["selected_providers"]] == [
        ("paid", None)
    ]


def test_a_cover_is_checked_when_it_is_saved(house):
    session_id = house.book(service="audio_cpp", model=BASE)
    other = house.book(service="audio_cpp", model=BASE)
    guest = house.link(session_id)

    def picture(owner):
        path = house.services["paths"].artifacts / f"{uuid4()}.png"
        path.write_bytes(b"\x89PNG\r\n\x1a\n")
        return (
            house.services["services"]
            .artifacts.register(path, kind="image", role="cover", session_id=owner)
            .id
        )

    own, foreign = picture(session_id), picture(other)
    answers = [
        guest.patch(session_id, "output", {"cover_artifact_id": value})
        for value in (foreign, str(uuid4()))
    ]
    assert [answer.status_code for answer in answers] == [422, 422]
    assert answers[0].get_json()["error"]["message"] == answers[1].get_json()["error"]["message"]
    revision = str(house.settings(session_id, "output")["revision"])
    path = f"/sessions/{session_id}/settings/output"
    unknown = {"value": {"cover_artifact_id": str(uuid4())}}
    assert house.own("PATCH", path, unknown, If_Match=revision).status_code == 422
    assert guest.patch(session_id, "output", {"cover_artifact_id": own}).status_code == 200
    assert guest.patch(session_id, "output", {"title": "A title"}).status_code == 200


def test_a_request_nested_too_deeply_is_refused(cloned):
    path = f"/sessions/{cloned.session_id}/generation-runs"
    for levels in (600, 5000, 100_000):
        body = '{"run_override":' * levels + "1" + "}" * levels
        answer = cloned.guest("POST", path, data=body)
        assert answer.status_code == 400, (levels, answer.get_json())
        assert answer.get_json()["error"]["message"] == (
            "The request is nested too deeply to be read."
        )
    assert cloned.guest("POST", path, {}).status_code == 202


def test_a_subtitle_of_another_project_is_not_found(cloned):
    house, guest, session_id = cloned.house, cloned.guest, cloned.session_id
    path = house.services["paths"].artifacts / "other.srt"
    path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello.\n", encoding="utf-8")
    foreign = house.services["services"].artifacts.register(
        path, kind="subtitle", role="transcription", session_id=house.project()
    )
    kinds = [
        ("dispatch-runs", {"kind": "translation", "target_language": "de"}),
        ("source-cleaning-dispatch-runs", {}),
        ("speech-optimization-dispatch-runs", {"tts_service": "audio.cpp"}),
    ]
    for ask, (kind, body) in [(guest, kind) for kind in kinds] + [(house.own, kinds[0])]:
        known, unknown = [
            ask("POST", f"/sessions/{session_id}/{kind}", {**body, "source_artifact_id": value})
            for value in (foreign.id, str(uuid4()))
        ]
        assert known.status_code == unknown.status_code == 404, (kind, known.get_json())
        assert known.get_json()["error"]["message"] == unknown.get_json()["error"]["message"]


def test_a_request_sent_again_gets_its_answer_after_the_owner_has_chosen_anew(cloned, monkeypatch):
    house = cloned.house
    house.paid_service()
    session_id = house.book(service="paid", model="paid-hd", voice="alloy")
    guest = house.link(session_id)
    text = house.services["paths"].artifacts / "clean.txt"
    text.write_text("A short sentence.", encoding="utf-8")
    source = house.services["services"].artifacts.register(
        text, kind="document", role="clean_text", session_id=session_id
    )
    named = {"run_override": {"tts": {"model": "paid-hd"}}}
    sent = []

    def send(path, body):
        sent.append((path, body))
        return guest(
            "POST", f"/sessions/{session_id}/{path}", body, Idempotency_Key=f"again-{path}"
        )

    started = send("generation-runs", named)
    assert started.status_code == 202, started.get_json()
    house.work()
    for path, body in (
        ("output-assemblies", named),
        ("generation-admissions", named),
        (
            "speech-optimization-dispatch-runs",
            {"source_artifact_id": source.id, "tts_service": "paid"},
        ),
    ):
        answer = send(path, body)
        assert answer.status_code in (201, 202), (path, answer.get_json())
    # The owner moves the project to the computer's own engine.
    house.choose(session_id, service="audio_cpp", model=BASE, voice="AuntVoice")

    for path, body in list(sent):
        again = send(path, body)
        assert again.status_code in (201, 202), (path, again.get_json())
        # A new request is compared with what the project has now.
        refused(guest("POST", f"/sessions/{session_id}/{path}", body), SERVICES_STAY)


def test_a_refused_request_leaves_its_key_free(cloned):
    house = cloned.house
    house.paid_service()
    session_id = house.book(service="paid", model="paid-hd", voice="alloy")
    guest = house.link(session_id)

    def start(model):
        return guest(
            "POST",
            f"/sessions/{session_id}/generation-runs",
            {"run_override": {"tts": {"model": model}}},
            Idempotency_Key="one-key-for-the-run",
        )

    refused(start("paid-small"), SERVICES_STAY)
    # The same key with the same body, once the owner has chosen that model.
    house.choose(session_id, service="paid", model="paid-small", voice="alloy")
    answer = start("paid-small")
    assert answer.status_code == 202, answer.get_json()


def test_a_repeated_proposal_gets_its_answer_after_the_owner_has_chosen_anew(cloned, monkeypatch):
    house, session_id = cloned.house, cloned.session_id
    first = "anthropic/claude-opus-5-6"

    def choose(model):
        revision = house.settings(session_id, "correction")["revision"]
        chosen = house.own(
            "PATCH",
            f"/sessions/{session_id}/settings/correction",
            {"value": {"model_name": model}},
            If_Match=str(revision),
        )
        assert chosen.status_code == 200, chosen.get_json()

    choose(first)
    active = SimpleNamespace(revision_number=1, reviewed=False)
    monkeypatch.setattr(house.services["media_edit"], "_plan", lambda *_: (active, active))
    guest = house.link(session_id)

    def propose():
        return guest(
            "POST",
            f"/sessions/{session_id}/media-edit/propose",
            {"revision": 1, "instructions": "Remove pauses.", "model": first},
            Idempotency_Key="one-key-for-the-proposal",
        )

    proposed = propose()
    assert proposed.status_code == 202, proposed.get_json()
    choose("anthropic/claude-sonnet-5-6")
    again = propose()
    assert again.status_code == 202, again.get_json()
    assert again.headers["Idempotency-Replayed"] == "true"


def test_only_the_recogniser_answers_to_several_names():
    held = {
        "stt": {
            "stt_engine": "whisper",
            "qwen_asr_model": "qwen3_asr_0_6b",
            "stt_model_quantization": "f16",
        }
    }
    assert refused_choices({"stt_engine": "Whisper"}, held)[0] == []
    for name, other in (
        ("qwen_asr_model", "qwen3_asr_1_7b"),
        ("stt_model_quantization", "q8_0"),
    ):
        assert refused_choices({name: held["stt"][name]}, held)[0] == []
        assert refused_choices({name: other}, held)[0] == [name]


def test_a_services_own_name_for_the_projects_model_is_that_model():
    held = {"tts": {"service": "elevenlabs", "model": "eleven_multilingual_v2"}}
    same = {"elevenlabs_model": "eleven_multilingual_v2"}
    assert refused_choices(same, held)[0] == []
    other = {"elevenlabs_model": "eleven_v3"}
    assert refused_choices(other, held)[0] == ["elevenlabs_model"]
    # Once the project keeps a name of its own for the service, that one counts.
    held["tts"]["elevenlabs_model"] = "eleven_v3"
    assert refused_choices(other, held)[0] == []
    assert refused_choices(same, held)[0] == ["elevenlabs_model"]


def test_a_built_in_voice_of_a_guest_takes_nothing_of_the_library(house):
    house.engine.models = [HYBRID]
    house.voice("AuntVoice", "The words of aunt.", 440)
    # A voice of the owner's that happens to be called like a built-in one.
    house.voice("alba", "The words of the owner's alba.", 550)
    session_id = house.book(service="audio_cpp", model=HYBRID, voice="AuntVoice")
    guest = house.link(session_id)

    changed = guest.patch(session_id, "tts", {"voice": "alba"})
    assert changed.status_code == 200, changed.get_json()
    started = guest("POST", f"/sessions/{session_id}/generation-runs", {})
    assert started.status_code == 202, started.get_json()
    house.work()

    assert house.last_job() == ("succeeded", None)
    [spoken] = house.engine.spoken
    assert spoken.get("voice") == "alba" and "voice_ref" not in spoken
    assert "owner's alba" not in json.dumps(spoken)
    library = hashlib.sha256(recording(550)).hexdigest()
    with house.database.session() as session:
        kept = session.query(m.Artifact).filter_by(session_id=session_id).all()
        assert library not in {item.content_hash for item in kept}
        assert not [
            row
            for row in session.query(ProjectSpeechReference).filter_by(session_id=session_id)
            if row.selector_json.get("voice") == "alba" and row.input_artifact_id
        ]


def test_a_guest_names_the_analysis_model_the_owner_saved_for_the_purpose(cloned):
    house, session_id = cloned.house, cloned.session_id
    revision = house.settings(session_id)["revision"]
    saved = house.own(
        "PATCH",
        f"/sessions/{session_id}/settings/tts",
        {
            "value": {
                "speech_analysis_preferences": {
                    "delivery": {"model_name": "anthropic/claude-opus-5-6"}
                }
            }
        },
        If_Match=str(revision),
    )
    assert saved.status_code == 200, saved.get_json()
    guest = house.link(session_id)
    plan = guest("GET", f"/sessions/{session_id}/generation-segments").get_json()[
        "active_plan_revision_id"
    ]

    def draft(model, purpose="delivery"):
        return guest(
            "POST",
            f"/sessions/{session_id}/performance-plans",
            {
                "expected_plan_revision_id": plan,
                "mode": "manual",
                "purpose": purpose,
                "annotation_format": "xml",
                "model_name": model,
            },
        )

    made = draft("anthropic/claude-opus-5-6")
    assert made.status_code == 201, made.get_json()
    refused(draft("anthropic/claude-sonnet-5-6"), SERVICES_STAY)
    # Saved for one purpose only.
    refused(draft("anthropic/claude-opus-5-6", "speakers"), SERVICES_STAY)
