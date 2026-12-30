"""Only the owner of the computer reads its folders and programs in an answer."""

from __future__ import annotations

import json

import pytest

from pandrator.web.db.models import SessionRecord, new_id
from pandrator.web.http.host_details import without_host_details
from pandrator.web.providers import capabilities
from tests.test_account_authentication_integration import case as case  # noqa: F401
from tests.test_collaboration_authentication import PASSWORD, enable, new_account

PROGRAM = "/home/somebody/tools/ffmpeg"
ROUTES = (
    "/artifacts",
    "/artifacts?output_only=true",
    "/artifacts?output_only=true&view=summary",
    "/capabilities",
    "/capabilities?refresh=1",
    "/events/snapshot",
)


class _Caller:
    def __init__(self, client, headers):
        self.client, self.headers = client, headers

    def get(self, path):
        response = self.client.get(f"/api/v1{path}", headers=self.headers)
        assert response.status_code == 200, response.get_json()
        return response.get_json()

    def post(self, path, body, status=201):
        response = self.client.post(f"/api/v1{path}", json=body, headers=self.headers)
        assert response.status_code == status, response.get_json()
        return response.get_json()


@pytest.fixture
def probes(case, monkeypatch):
    """Capabilities as they look on a computer with all programs; counts the probes."""
    count = []

    def probe(_paths):
        count.append(1)
        return {
            "ffmpeg": {
                "available": True,
                "path": PROGRAM,
                "burn_path": "C:\\Users\\Some Body\\ff.exe",
            },
            "stt": {
                "executable": "\\\\server\\share\\crispasr.exe",
                "reason": f"The program {PROGRAM} did not start. See https://example.org/help.",
                "models": [
                    {"repository": "ggerganov/whisper.cpp", "label": "VA-API (AMD / Intel)"}
                ],
            },
        }

    monkeypatch.setattr(capabilities, "probe_stable_capabilities", probe)
    return count


@pytest.fixture
def owner(case, probes):
    return _Caller(case.client, {"X-CSRF-Token": case.csrf})


def output_of(case, caller, name):
    """A project of the caller with one finished file."""
    session_id = caller.post(
        "/sessions", {"name": name, "workflow_kind": "audiobook", "source_language": "en"}
    )["id"]
    services = case.app.extensions["pandrator"]
    target = services["paths"].artifacts / f"{session_id}.m4b"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"audio")
    services["services"].artifacts.register(
        target, kind="audio", role="export", session_id=session_id
    )
    services["jobs"].enqueue(
        "voice.normalize_recording",
        {"ffmpeg_executable": PROGRAM, "output": str(target), "session_id": session_id},
        session_id=session_id,
    )
    return session_id


def paths_in(case, answer):
    text = json.dumps(answer)
    known = (str(case.app.extensions["pandrator"]["paths"].root), PROGRAM, "Users", "server")
    return [path for path in known if path in text]


def test_the_owner_still_reads_paths_and_can_probe_again(case, owner, probes):
    output_of(case, owner, "Book")
    listed = owner.get("/artifacts?output_only=true")["items"]
    assert [item["path"] for item in listed if item["role"] == "export"][0].endswith(".m4b")
    assert all("path" not in item for item in owner.get("/artifacts")["items"])
    assert owner.get("/capabilities")["ffmpeg"]["path"] == PROGRAM
    snapshot = owner.get("/events/snapshot")
    assert snapshot["capabilities"]["ffmpeg"]["path"] == PROGRAM
    assert snapshot["jobs"]["items"][0]["payload_json"]["ffmpeg_executable"] == PROGRAM
    before = len(probes)
    owner.get("/capabilities?refresh=1")
    assert len(probes) == before + 1


def test_another_account_reads_no_path(case, owner, probes, monkeypatch):
    new_account(case)
    enable(case, monkeypatch)
    client = case.app.test_client()
    login = client.post("/api/v1/auth/login", json={"login_name": "alice", "password": PASSWORD})
    alice = _Caller(client, {"X-CSRF-Token": login.get_json()["csrf_token"]})
    output_of(case, alice, "Her book")
    owner.get("/capabilities")
    before = len(probes)
    for route in ROUTES:
        answer = alice.get(route)
        assert paths_in(case, answer) == [], route
    assert len(probes) == before
    assert len(alice.get("/artifacts?output_only=true")["items"]) == 1
    (job,) = alice.get("/events/snapshot")["jobs"]["items"]
    assert job["payload_json"]["session_id"] == job["session_id"]
    known = alice.get("/capabilities")
    assert known["ffmpeg"] == {"available": True, "path": None, "burn_path": None}
    assert known["stt"]["reason"] == "The program … did not start. See https://example.org/help."
    assert known["stt"]["models"] == [
        {"repository": "ggerganov/whisper.cpp", "label": "VA-API (AMD / Intel)"}
    ]


def test_a_guest_with_a_management_link_reads_no_path(case, owner, probes):
    session_id = output_of(case, owner, "Shared book")
    sharing = {"expected_revision": 0, "enabled": True, "public_origin": "http://localhost"}
    shared = case.client.put("/api/v1/admin/public-sharing", json=sharing, headers=owner.headers)
    assert shared.status_code == 200, shared.get_json()
    with case.database.snapshot_session() as session:
        project_id = session.get(SessionRecord, session_id).project_id
    made = owner.post(
        f"/projects/{project_id}/links",
        {"label": "Guest", "mode": "manage_project", "expires_in_days": 7, "request_key": new_id()},
        status=200,
    )
    link, token = made["link"]["id"], made["url"].split("#token=")[1]
    client = case.app.test_client()
    redeemed = client.post(f"/api/v1/public-links/{link}/redeem", json={"token": token})
    assert redeemed.status_code == 200, redeemed.get_json()
    guest = _Caller(
        client,
        {"X-CSRF-Token": redeemed.get_json()["csrf_token"], "X-Pandrator-Project-Link": link},
    )
    owner.get("/capabilities")
    before = len(probes)
    for route in ROUTES:
        assert paths_in(case, guest.get(route)) == [], route
    assert len(probes) == before
    assert len(guest.get("/artifacts?output_only=true")["items"]) == 1


def test_what_a_person_wrote_is_not_cut_for_containing_a_stroke() -> None:
    wrote = "Speak /softly/ and clearly."
    begins = "/softly/ at first, then out loud."
    words = {
        "generation_prompt": wrote,
        "negative_prompt": begins,
        "prompt": begins,
        "instructions": begins,
        "style_instructions": wrote,
        "instruction": begins,
        "general_direction": begins,
        "direction": wrote,
        "directions": [begins],
        "description": begins,
        "voice_description": wrote,
        "notes": [wrote, begins],
        "goal": begins,
        "session_context": begins,
        "lyrics": begins,
        "question": begins,
        "stt_hotwords": begins,
        # The terms are a person's words, whatever they are.
        "glossary": {"and/or": "/or/", "url": "/address/", "/detail/": begins},
    }
    assert without_host_details(words) == words
    # Where things lie and run stays hidden.
    hidden = without_host_details(
        {
            "executable": PROGRAM,
            "base_url": "http://192.168.1.4:8020",
            "message": f"http://192.168.1.4:8020 did not run {PROGRAM}.",
            "result_summary": {"path": PROGRAM},
            "context": {"api_base": "http://192.168.1.4:8020", "detail": "from 192.168.1.4"},
        }
    )
    assert "somebody" not in json.dumps(hidden) and "192.168" not in json.dumps(hidden)

    # A context is also a table of the program's own fields, each judged by its name.
    table = {
        "source_profile": "document",
        "audio_path": "/home/someone/book.wav",
        "note": "Speak /softly/",
    }
    assert without_host_details({"context": table}) == {"context": {**table, "audio_path": None}}
