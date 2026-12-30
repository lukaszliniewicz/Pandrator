"""A recording that is deleted for good leaves neither its file nor its name behind."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from pandrator.web.db.models import (
    Artifact,
    SessionRecord,
    SourceAsset,
    TranslationProject,
    TranslationProjectBranch,
    TranslationProjectOperation,
    UploadSessionRecord,
    Voice,
    VoiceSample,
    utcnow,
)
from pandrator.web.projects.models import Project
from pandrator.web.sessions import source_deletion
from pandrator.web.sessions.session_purge import SessionPurgeService
from pandrator.web.sessions.source_deletion import SourceDeletion
from pandrator.web.sources.source_library import SourceLibraryService
from tests.test_project_space import client as client  # noqa: F401
from tests.test_project_space import library as library  # noqa: F401


class Sources:
    def __init__(self, library):
        self.library = library
        self.service = SourceLibraryService(library.database, library.artifacts)
        self.deletion = SourceDeletion(library.artifacts)
        self.purge = SessionPurgeService(library.database, library.paths)

    def add(self, *projects, name="private-interview.mp4"):
        """A source that was uploaded in the first project and is attached to all of them."""
        artifact = self.library.file(
            "upload", 5000, project=projects[0], kind="video", original_filename=name
        )
        with self.library.database.session() as session:
            session.add(
                UploadSessionRecord(
                    workspace_id=artifact.workspace_id,
                    filename=name,
                    size_bytes=5000,
                    chunk_size=5000,
                    chunk_count=1,
                    temporary_relative_path=f"uploads/{artifact.id}",
                    state="completed",
                    result_json={"artifact_id": artifact.id},
                    expires_at=utcnow(),
                )
            )
        asset = self.service.ensure_for_artifact(artifact.id, display_name=name)
        links = [self.service.attach(project.id, asset.id) for project in projects]
        return artifact, asset.id, links

    def detach(self, project, link):
        self.service.detach(project.id, link["id"], link["revision"])

    def revision(self, asset_id):
        with self.library.database.snapshot_session() as session:
            return session.get(SourceAsset, asset_id).revision

    def trash(self, asset_id):
        return self.service.set_state(asset_id, self.revision(asset_id), "trashed")

    def rows(self, model):
        with self.library.database.snapshot_session() as session:
            return list(session.scalars(select(model.id)))

    def trash_project(self, project):
        with self.library.database.snapshot_session() as session:
            revision = session.get(SessionRecord, project.id).revision
        return self.library.sessions.trash(project.id, revision)

    def delete_project(self, project):
        preview = self.purge.preview(project.id)
        assert preview["can_purge"], preview["blockers"]
        done = self.purge.purge(project.id, preview["revision"], preview["impact_token"])
        assert done == {"state": "complete"}


@pytest.fixture
def sources(library):  # noqa: F811
    return Sources(library)


def names(library):
    """Every text of the library's database file, to look for what should be gone."""
    with library.database.engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
        return "\n".join(connection.connection.driver_connection.iterdump())


def test_a_source_in_the_trash_is_deleted_with_its_file_and_its_name(library, client, sources):  # noqa: F811
    artifact, asset_id, (link,) = sources.add(library.film)
    preview = library.file("source_video_preview", 700, parents=[artifact.id], kind="video")
    url = f"/api/v1/sources/{asset_id}/purge"

    def delete(revision=None):
        return client.post(url, headers={"If-Match": f'"{revision or sources.revision(asset_id)}"'})

    assert delete().get_json()["error"]["message"] == "Move this source to the trash first."
    sources.detach(library.film, link)
    sources.trash(asset_id)
    assert client.post(url).status_code == 428
    assert delete(99).get_json()["error"]["code"] == "revision_conflict"

    answer = delete()

    assert answer.get_json() == {"id": asset_id, "state": "deleted", "freed_bytes": 5000}
    assert not library.there(artifact) and not library.there(preview)
    assert sources.rows(SourceAsset) == sources.rows(UploadSessionRecord) == []
    assert "private-interview" not in names(library)
    assert delete(1).status_code == 404


def test_a_file_that_something_else_uses_is_not_deleted(library, sources):  # noqa: F811
    artifact, asset_id, (link,) = sources.add(library.film)
    sources.detach(library.film, link)
    sources.trash(asset_id)
    with library.database.session() as session:
        voice = Voice(name="Guest", workspace_id=artifact.workspace_id)
        session.add(voice)
        session.flush()
        sample = VoiceSample(
            voice_id=voice.id, artifact_id=artifact.id, workspace_id=artifact.workspace_id
        )
        session.add(sample)
        session.flush()
        sample_id = sample.id

    with pytest.raises(source_deletion.SourceInUse, match="A voice of the voice library"):
        sources.deletion.delete(asset_id)

    assert library.there(artifact) and sources.rows(VoiceSample) == [sample_id]


def test_a_file_that_cannot_be_removed_keeps_its_source(library, sources, monkeypatch):  # noqa: F811
    artifact, asset_id, (link,) = sources.add(library.film)
    sources.detach(library.film, link)
    sources.trash(asset_id)

    def open_elsewhere(*_arguments, **_options):
        raise PermissionError("The file is open in another program.")

    monkeypatch.setattr(source_deletion, "remove_managed_entry", open_elsewhere)
    with pytest.raises(PermissionError):
        sources.deletion.delete(asset_id)

    assert library.there(artifact) and sources.rows(SourceAsset) == [asset_id]


def test_deleting_a_project_can_take_along_the_sources_only_it_uses(library, client, sources):  # noqa: F811
    other = library.sessions.create("Other film", workflow_kind="voiceover")
    own, own_id, _links = sources.add(library.film)
    shared, shared_id, _links = sources.add(library.film, other, name="shared.mp4")
    sources.trash_project(library.film)
    url = f"/api/v1/sessions/{library.film.id}"

    preview = client.get(f"{url}/purge-preview").get_json()
    body = {key: preview[key] for key in ("impact_token",)}
    body["expected_revision"] = preview["revision"]

    assert preview["own_sources"] == [
        {"id": own_id, "display_name": "private-interview.mp4", "size_bytes": 5000}
    ]
    assert client.post(f"{url}/purge", json={**body, "delete_sources": "all"}).status_code == 400
    refused = client.post(f"{url}/purge", json={**body, "delete_sources": [shared_id]})
    assert refused.status_code == 409

    answer = client.post(f"{url}/purge", json={**body, "delete_sources": [own_id]})

    assert answer.get_json() == {"state": "complete", "kept_sources": []}
    assert not library.paths.managed_path(own.relative_path).exists()
    assert library.there(shared) and sources.rows(SourceAsset) == [shared_id]
    assert "private-interview" not in names(library)


def test_the_source_of_several_languages_goes_when_the_last_language_has_gone(library, sources):  # noqa: F811
    source = library.film
    artifact, asset_id, _links = sources.add(source)
    checkpoint = library.file("transcription", 10, kind="json", parents=[artifact.id])
    languages = {
        language: library.sessions.create(
            language, workflow_kind="voiceover", project_id=source.project_id
        )
        for language in ("pl", "ja")
    }
    with library.database.session() as session:
        project = TranslationProject(
            name="Film",
            source_session_id=source.id,
            project_root_id=source.project_id,
            checkpoint_artifact_id=checkpoint.id,
            source_content_hash="a" * 64,
            source_language="en",
        )
        session.add(project)
        session.flush()
        for language, branch in languages.items():
            session.add(
                TranslationProjectBranch(
                    project_id=project.id,
                    session_id=branch.id,
                    target_language=language,
                    source_checkpoint_artifact_id=checkpoint.id,
                    source_content_hash="a" * 64,
                )
            )
    sources.trash_project(source)
    for left in (2, 1):
        assert f"language_versions:{left}" in sources.purge.preview(source.id)["blockers"]
        _language, branch = languages.popitem()
        sources.trash_project(branch)
        sources.delete_project(branch)

    assert sources.purge.preview(source.id)["blockers"] == []
    sources.delete_project(source)
    sources.deletion.delete(asset_id, trashed=False)

    for model in (
        SessionRecord,
        TranslationProject,
        TranslationProjectOperation,
        SourceAsset,
        Artifact,
        Project,
    ):
        assert sources.rows(model) == [], model
    assert not library.paths.managed_path(artifact.relative_path).exists()


def test_the_trash_empties_itself_only_after_the_chosen_time(library, sources, monkeypatch):  # noqa: F811
    def trashed():
        _artifact, asset_id, (link,) = sources.add(library.film)
        sources.detach(library.film, link)
        return asset_id, sources.trash(asset_id)["purge_after"]

    before_the_policy, no_date = trashed()
    sources.purge.update_policy(0, 7)
    due, date = trashed()
    restored, _date = trashed()
    back = sources.service.set_state(restored, sources.revision(restored), "current")

    assert no_date is None and date is not None and back["purge_after"] is None
    listed = {
        item["id"]: item for item in sources.service.list(include_trashed=True, view="compact")
    }
    assert listed[due]["purge_after"] == date
    assert sources.deletion.sweep() == 0
    assert sources.deletion.sweep(utcnow() + timedelta(days=8)) == 5000
    assert set(sources.rows(SourceAsset)) == {before_the_policy, restored}

    # Restored and thrown away again while the sweep was on its way to it.
    again, _date = trashed()
    delete = sources.deletion.delete

    def later(asset_id, revision=None, **options):
        sources.service.set_state(asset_id, sources.revision(asset_id), "current")
        sources.trash(asset_id)
        return delete(asset_id, revision, **options)

    monkeypatch.setattr(sources.deletion, "delete", later)
    assert sources.deletion.sweep(utcnow() + timedelta(days=8)) == 0
    monkeypatch.undo()
    assert again in sources.rows(SourceAsset)

    due, _date = trashed()
    sources.purge.update_policy(1, None)
    assert sources.deletion.sweep(utcnow() + timedelta(days=8)) == 0
    assert due in sources.rows(SourceAsset)
