"""What was said in a voice's recordings goes with the voice."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest

from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.accounts.identity import initial_personal_workspace
from pandrator.web.api import create_app
from pandrator.web.db.models import Artifact, Voice, VoiceSample, utcnow
from pandrator.web.voices.voice_library import (
    remove_files_without_a_voice,
    remove_uploaded_recordings,
)
from tests.web_test_support import prepare_web_test_data_root


@pytest.fixture
def case(tmp_path):
    prepare_web_test_data_root(tmp_path)
    bootstrap = BootstrapTokenStore()
    token = bootstrap.issue()
    app = create_app(data_root=tmp_path, testing=True, bootstrap_tokens=bootstrap)
    services = app.extensions["pandrator"]
    client = app.test_client()
    signed_in = client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()
    yield SimpleNamespace(
        client=client,
        headers={"X-CSRF-Token": signed_in["csrf_token"]},
        database=services["database"],
        paths=services["paths"],
        artifacts=services["artifacts"],
    )
    services["database"].dispose()


def _voice(case, name: str) -> tuple[str, list[str]]:
    """A voice with one sample and its transcript, as the jobs leave them."""
    with case.database.session() as session:
        workspace = initial_personal_workspace(session).id
        voice = Voice(name=name, language="en", workspace_id=workspace)
        session.add(voice)
        session.flush()
        voice_id = voice.id
    folder = case.paths.voices / voice_id
    run = folder / "transcriptions" / "a-run"
    run.mkdir(parents=True)
    (run / "extracted.wav").write_bytes(b"what was said, once more")
    sample_file, transcript = folder / "sample.wav", run / "words.srt"
    sample_file.write_bytes(f"the voice of {name}".encode())
    transcript.write_text(f"What {name} said", encoding="utf-8")
    sample = case.artifacts.register(sample_file, kind="audio", role="voice_sample")
    words = case.artifacts.register(
        transcript, kind="srt", role="voice_transcription", parent_ids=[sample.id]
    )
    with case.database.session() as session:
        session.add(VoiceSample(voice_id=voice_id, artifact_id=sample.id, workspace_id=workspace))
    return voice_id, [sample.id, words.id]


def _states(case, artifacts: list[str]) -> set[str]:
    with case.database.session() as session:
        return {session.get(Artifact, identifier).state for identifier in artifacts}


def test_a_deleted_voice_leaves_no_recording_and_no_transcript(case):
    gone, gone_files = _voice(case, "Anna")
    kept, kept_files = _voice(case, "Ben")
    response = case.client.delete(
        f"/api/v1/voices/{gone}", headers={**case.headers, "If-Match": "1"}
    )
    assert response.status_code == 204, response.get_json()
    assert not (case.paths.voices / gone).exists()
    assert _states(case, gone_files) == {"deleted"}
    assert (case.paths.voices / kept / "transcriptions" / "a-run" / "words.srt").is_file()
    assert _states(case, kept_files) == {"current"}


def test_a_deleted_sample_takes_its_transcript_along(case):
    voice, files = _voice(case, "Anna")
    with case.database.session() as session:
        sample = session.query(VoiceSample).filter_by(voice_id=voice).one().id
    response = case.client.delete(
        f"/api/v1/voices/{voice}/samples/{sample}", headers={**case.headers, "If-Match": "1"}
    )
    assert response.status_code < 300, response.get_json()
    assert _states(case, files) == {"deleted"}
    assert [path for path in (case.paths.voices / voice).rglob("*") if path.is_file()] == []


def test_what_earlier_versions_left_is_removed_unless_a_sample_uses_it(case):
    left, left_files = _voice(case, "Anna")
    shared, shared_files = _voice(case, "Ben")
    other, _files = _voice(case, "Cleo")
    with case.database.session() as session:
        for voice in (left, shared):
            session.delete(session.query(VoiceSample).filter_by(voice_id=voice).one())
            session.flush()
            session.delete(session.get(Voice, voice))
        # Long ago one recording could belong to two voices.
        session.query(VoiceSample).filter_by(voice_id=other).one().artifact_id = shared_files[0]

    unknown = case.paths.voices / "of-a-newer-database" / "sample.wav"
    unknown.parent.mkdir()
    unknown.write_bytes(b"a voice that this database never had")

    assert remove_files_without_a_voice(case.database, case.paths) == 1
    assert unknown.is_file()
    assert not (case.paths.voices / left).exists()
    assert _states(case, left_files) == {"deleted"}
    assert (case.paths.voices / shared / "sample.wav").is_file()
    assert _states(case, shared_files) == {"current"}


def test_a_raw_recording_that_came_to_nothing_goes_after_a_day(case):
    raw = case.paths.temporary / "voice-raw.webm"
    raw.parent.mkdir(parents=True, exist_ok=True)
    raw.write_bytes(b"a cough")
    upload = case.artifacts.register(raw, kind="audio", role="recording_upload")
    assert remove_uploaded_recordings(case.database, case.paths, utcnow() - timedelta(days=1)) == 0
    assert raw.is_file()
    assert remove_uploaded_recordings(case.database, case.paths, utcnow()) == 1
    assert not raw.exists()
    assert _states(case, [upload.id]) == {"deleted"}
