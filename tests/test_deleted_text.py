"""'Delete permanently' reaches the texts that are kept outside a project."""

from __future__ import annotations

import io
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pydub import AudioSegment
from sqlalchemy import select, text, update

from pandrator.web.db import maintenance
from pandrator.web.db.models import (
    ApiIdempotency,
    AppSetting,
    Artifact,
    ArtifactEdge,
    Base,
    Job,
    Project,
    ProjectLink,
    ProjectLinkSubmission,
    SessionRecord,
    SourceAsset,
    Voice,
    VoiceSample,
    utcnow,
)
from pandrator.web.jobs.jobs import Worker
from pandrator.web.sessions.session_purge import SessionPurgeService
from pandrator.web.startup import StartupMaintenance
from tests.project_copy_test_support import seed_copy_model
from tests.test_account_authentication_integration import case as case  # noqa: F401
from tests.test_collaboration_authentication import enable
from tests.test_two_person_collaboration_flow import _headers, _login

WORD = "Quetzalcoatlus"
SUBTITLES = (
    f"1\n00:00:01,000 --> 00:00:03,500\nThe {WORD} could fly.\n\n"
    "2\n00:00:06,000 --> 00:00:09,000\nNobody knows how far.\n"
)
PREVIEW = "/api/v1/services/tts/openai/preview"


def _ok(response, status=200):
    assert response.status_code == status, response.get_json()
    return response.get_json()


def _tables_with(database, word):
    with database.snapshot_session() as session:
        return {
            table.name
            for table in Base.metadata.tables.values()
            for row in session.execute(text(f'SELECT * FROM "{table.name}"'))
            if word in str(tuple(row))
        }


def _maintain(case):
    """The hourly pass, a year later for receipts and previews."""
    past = utcnow() - timedelta(days=365)
    with case.database.immediate_session() as session:
        session.execute(update(ApiIdempotency).values(expires_at=past))
        session.execute(update(Job).values(updated_at=past))
        session.execute(
            update(Artifact).where(Artifact.role == "tts_voice_preview").values(updated_at=past)
        )
    services = case.app.extensions["pandrator"]["services"]
    runner = StartupMaintenance(case.database, services.paths, Mock(), Mock())
    runner._completed.set()
    runner._stop = Mock(wait=Mock(side_effect=[False, True]))
    runner._periodic_purge()


def _delete_for_good(case, session_id):
    services = case.app.extensions["pandrator"]["services"]
    services.sessions.trash(session_id, services.sessions.get(session_id).revision)
    purge = SessionPurgeService(case.database, services.paths)
    impact = purge.preview(session_id)
    assert impact["can_purge"], impact["blockers"]
    done = purge.purge(session_id, impact["revision"], impact["impact_token"])
    assert done["state"] == "complete", done


@pytest.fixture(params=["one session"])
def project(case, monkeypatch, request):
    """A film with one unusual word in its subtitles and in their translation.

    The translation lies in the project's only session, or in one of its own. The
    source of a project with languages of their own cannot be deleted for good yet.
    """
    enable(case, monkeypatch)
    owner, csrf, _user = _login(case, "owner")
    services = case.app.extensions["pandrator"]["services"]

    def post(path, body, key=None, status=200):
        headers = _headers(csrf, key or f"deleted-text-{uuid4()}")
        return _ok(owner.post(f"/api/v1{path}", json=body, headers=headers), status)

    source = post(
        "/sessions",
        {"name": "Film", "workflow_kind": "subtitles", "source_language": "en"},
        status=201,
    )
    uploaded = _ok(
        owner.post(
            "/api/v1/uploads",
            data={"session_id": source["id"], "file": (io.BytesIO(SUBTITLES.encode()), "film.srt")},
            headers=_headers(csrf, "deleted-text-upload"),
        ),
        201,
    )
    polish = source["id"]
    if request.param == "languages":
        revision = _ok(owner.get(f"/api/v1/sessions/{polish}"))["revision"]
        group = post(
            f"/sessions/{source['id']}/translation-project",
            {
                "checkpoint_artifact_id": uploaded["attachment"]["subtitle_revision"][
                    "artifact_id"
                ],
                "expected_revision": revision,
            },
        )["project"]
        group = post(
            f"/translation-projects/{group['id']}/branches",
            {"expected_revision": group["revision"], "targets": [{"target_language": "pl"}]},
        )["project"]
        polish = group["branches"][0]["session_id"]
    with case.database.snapshot_session() as session:
        folder = services.paths.sessions / session.get(SessionRecord, polish).storage_key
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "polish.srt").write_text(SUBTITLES.replace("could fly", "latał"), encoding="utf-8")
    translation = services.artifacts.register(
        folder / "polish.srt", kind="srt", role="translation", session_id=polish
    )
    services.workflow_handlers.subtitles.store_srt_document(polish, translation, "translation")
    return SimpleNamespace(
        owner=owner,
        csrf=csrf,
        post=post,
        services=services,
        project_id=source["project_id"],
        source_id=source["id"],
        polish=polish,
        translation=translation.id,
    )


def _send_a_correction(case, project):
    sharing = {"enabled": True, "public_origin": "http://localhost", "expected_revision": 0}
    _ok(project.owner.put("/api/v1/admin/public-sharing", json=sharing, headers=project.csrf))
    made = project.post(
        f"/projects/{project.project_id}/links",
        {
            "label": "Reviewer",
            "mode": "review_translation",
            "expires_in_days": 7,
            "target_artifact_id": project.translation,
            "request_key": str(uuid4()),
        },
    )
    link, token = made["link"]["id"], made["url"].split("token=")[1]
    guest = case.app.test_client()
    redeemed = _ok(
        guest.post(
            f"/api/v1/public-links/{link}/redeem",
            json={"token": token},
            headers={"Origin": "http://localhost"},
        )
    )
    headers = {"X-Pandrator-Project-Link": link, "X-CSRF-Token": redeemed["csrf_token"]}
    shown = _ok(guest.get(f"/api/v1/public-links/{link}/review?limit=50", headers=headers))
    sent = guest.post(
        f"/api/v1/public-links/{link}/submissions",
        json={
            "expected_source_hash": shown["target_hash"],
            "changes": [{"segment_id": shown["items"][0]["id"], "text": f"{WORD} umiał latać."}],
            "reviewer_label": "Ewa",
        },
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert sent.status_code < 300, sent.get_json()
    return link, lambda: guest.get(f"/api/v1/public-links/{link}/review", headers=headers)


def _request_copy(case, project, key):
    url = f"/api/v1/projects/{project.project_id}"
    with case.database.snapshot_session() as session:
        workspace = session.get(Project, project.project_id).workspace_id
    provider, model = seed_copy_model(case, workspace)
    body = {"destination_workspace_id": workspace}

    def preview():
        return _ok(project.owner.post(f"{url}/copy-preview", json=body, headers=project.csrf))

    body["destination_connections"] = [
        {"requirement_id": item["id"], "provider_id": provider, "provider_model_id": model}
        for item in preview()["connection_requirements"]
    ]
    shown = preview()
    assert shown["ready"], shown["blockers"]
    body |= {"expected_fingerprint": shown["fingerprint"], "name": "Second"}
    return lambda: project.owner.post(f"{url}/copy", json=body, headers=_headers(project.csrf, key))


def _run(project):
    worker = Worker(
        project.services.jobs, "deleted-text", project.services.workflow_handlers.handlers()
    )
    assert worker.run_once()


def _hear_a_voice(case, project, monkeypatch):
    handlers = project.services.workflow_handlers
    monkeypatch.setattr(handlers.voice_references, "require_qwen_voice", Mock())
    monkeypatch.setattr(
        handlers.tts_providers, "synthesize", Mock(return_value=AudioSegment.silent(25))
    )
    job = project.post(
        PREVIEW.removeprefix("/api/v1"),
        {"text": f"The {WORD} could fly.", "model": "tts-1", "voice": "alloy"},
        status=202,
    )
    _run(project)
    done = project.services.jobs.get(job["id"])
    assert done.status == "succeeded", done.error_message
    return done.result_json["artifact_id"]


def test_no_table_holds_a_word_of_a_project_deleted_for_good(case, project, monkeypatch):
    """Copied, corrected by a reviewer and heard as a preview; the word is then nowhere."""
    link, review = _send_a_correction(case, project)
    copy = _request_copy(case, project, "deleted-text-copy")
    job = _ok(copy(), 202)["id"]
    _run(project)
    made = _ok(copy(), 200)
    assert made["state"] == "succeeded", made
    preview = _hear_a_voice(case, project, monkeypatch)
    with case.database.snapshot_session() as session:
        preview_file = project.services.paths.managed_path(
            session.get(Artifact, preview).relative_path
        )
        assert preview_file.is_file()
        copied = list(
            session.scalars(
                select(SessionRecord.id).where(
                    SessionRecord.project_id == made["result"]["project_id"]
                )
            )
        )
        assert session.get(Job, job).payload_json["snapshot_zlib_b64"]

    # The copy is a project of its own: deleting the original leaves it whole.
    _delete_for_good(case, project.source_id)
    assert review().status_code in {401, 403, 404}
    _maintain(case)
    assert _tables_with(case.database, WORD)
    for identifier in copied:
        assert project.owner.get(f"/api/v1/sessions/{identifier}").status_code == 200
        with case.database.snapshot_session() as session:
            for artifact in session.scalars(
                select(Artifact).where(Artifact.session_id == identifier)
            ):
                assert project.services.paths.managed_path(artifact.relative_path).is_file()

    for identifier in copied:
        _delete_for_good(case, identifier)
    _maintain(case)
    assert _tables_with(case.database, WORD) == set()
    assert not preview_file.exists()
    # The uploaded original stays in the source library, where other projects can use it.
    with case.database.snapshot_session() as session:
        library = set(
            session.scalars(
                select(Artifact.relative_path).join(
                    SourceAsset, SourceAsset.artifact_id == Artifact.id
                )
            )
        )
    root = project.services.paths.root
    left = {
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file() and "sqlite" not in path.name and WORD.encode() in path.read_bytes()
    }
    assert left == library
    with case.database.snapshot_session() as session:
        assert session.get(Job, job).payload_json["snapshot_zlib_b64"] == ""
        assert session.scalar(select(ProjectLinkSubmission.id)) is None


@pytest.mark.parametrize("project", ["languages"], indirect=True)
def test_a_language_deleted_for_good_takes_its_corrections_and_ends_its_link(case, project):
    link, review = _send_a_correction(case, project)
    assert review().status_code == 200
    _delete_for_good(case, project.polish)
    assert review().status_code in {401, 403, 404}
    with case.database.snapshot_session() as session:
        assert session.scalar(select(ProjectLinkSubmission.id)) is None
        ended = session.get(ProjectLink, link)
        assert ended.revoked_at is not None and ended.revision == 2
        assert session.get(SessionRecord, project.source_id) is not None


def test_a_copy_answers_the_same_request_after_its_texts_were_removed(case, project):
    copy = _request_copy(case, project, "deleted-text-again")
    queued = _ok(copy(), 202)["id"]
    maintenance.forget_deleted_text(case.database, project.services.paths, 30)
    with case.database.snapshot_session() as session:
        assert session.get(Job, queued).payload_json["snapshot_zlib_b64"]
    _run(project)
    before = _ok(copy(), 200)
    counted = maintenance.forget_deleted_text(case.database, project.services.paths, 30)
    assert counted["project_copies"] == 1
    assert _ok(copy(), 200) == before
    assert _ok(project.owner.get(f"/api/v1/project-copies/{queued}")) == before
    again = maintenance.forget_deleted_text(case.database, project.services.paths, 30)
    assert again["project_copies"] == 0


def test_a_cancelled_copy_keeps_no_texts(case, project):
    queued = _ok(_request_copy(case, project, "deleted-text-cancel")(), 202)["id"]
    _ok(project.owner.post(f"/api/v1/jobs/{queued}/cancel", headers=project.csrf))
    maintenance.forget_deleted_text(case.database, project.services.paths, 30)
    with case.database.snapshot_session() as session:
        job = session.get(Job, queued)
        assert job.status == "canceled" and job.payload_json["snapshot_zlib_b64"] == ""


@pytest.fixture
def previews(case):
    """Old previews, each named by something else, and one that nothing names."""
    services = case.app.extensions["pandrator"]["services"]
    folder = services.paths.artifacts / "tts-previews"
    folder.mkdir(parents=True, exist_ok=True)
    old = utcnow() - timedelta(days=60)

    def make(name, *, updated_at=old):
        target = folder / f"{name}.wav"
        target.write_bytes(name.encode())
        artifact = services.artifacts.register(
            target, kind="audio", role="tts_voice_preview", metadata={"preview_text": WORD}
        )
        with case.database.immediate_session() as session:
            session.get(Artifact, artifact.id).updated_at = updated_at
        return artifact.id

    def left():
        maintenance.forget_deleted_text(case.database, services.paths, 30)
        with case.database.snapshot_session() as session:
            names = {
                row.relative_path.rsplit("/", 1)[-1].removesuffix(".wav")
                for row in session.scalars(
                    select(Artifact).where(Artifact.role == "tts_voice_preview")
                )
            }
        assert {path.stem for path in folder.glob("*.wav")} == names
        return names

    return SimpleNamespace(make=make, left=left, services=services, database=case.database)


def test_a_preview_goes_after_a_while_and_a_new_one_stays(previews):
    previews.make("old")
    previews.make("new", updated_at=utcnow() - timedelta(days=29))
    assert previews.left() == {"new"}


def test_a_preview_that_anything_names_stays(previews):
    kept = {
        name: previews.make(name)
        for name in ("sample", "design", "child", "metadata", "waiting", "setting", "by-path")
    }
    previews.make("nothing")
    database = previews.database
    with database.immediate_session() as session:
        workspace = session.get(Artifact, kept["sample"]).workspace_id
        voice = Voice(workspace_id=workspace, name="Kept", metadata_json={})
        designed = Voice(
            workspace_id=workspace,
            name="Designed",
            metadata_json={"google_voice_design": {"preview_artifact_id": kept["design"]}},
        )
        session.add_all([voice, designed])
        session.flush()
        session.add(
            VoiceSample(workspace_id=workspace, voice_id=voice.id, artifact_id=kept["sample"])
        )
        for name, metadata in (
            ("made-of-child", {}),
            ("made-of-metadata", {"provenance": {"source_preview_artifact_id": kept["metadata"]}}),
        ):
            session.add(
                Artifact(
                    id=name,
                    workspace_id=workspace,
                    kind="audio",
                    role="voice_sample",
                    relative_path=f"voices/{name}.wav",
                    metadata_json=metadata,
                )
            )
        session.flush()
        session.add(
            ArtifactEdge(
                parent_artifact_id=kept["child"], child_artifact_id="made-of-child", relation="made"
            )
        )
        session.add(
            Job(
                kind="voice.normalize_recording",
                workspace_id=workspace,
                status="queued",
                payload_json={"source_artifact_id": kept["waiting"]},
            )
        )
        session.add(AppSetting(key="test.voice", value_json={"heard": kept["setting"]}))
        path = session.get(Artifact, kept["by-path"]).relative_path
        session.add(AppSetting(key="test.path", value_json={"reference": f"/data/{path}"}))
    assert previews.left() == set(kept)
