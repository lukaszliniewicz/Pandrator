"""How much of the disk a project takes, and clearing what can be made again."""

from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import event, select, update

from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.artifacts.working_files import (
    remove_earlier_soundtracks,
    remove_unused_working_files,
)
from pandrator.web.db.database import Database
from pandrator.web.db.models import Artifact, SessionRecord, SourceAsset, utcnow
from pandrator.web.jobs.jobs import JobQueue
from pandrator.web.sessions.sessions import SessionService
from tests.web_test_support import prepare_web_test_data_root


class Library:
    def __init__(self, root: Path) -> None:
        self.paths = prepare_web_test_data_root(root)
        self.database = Database(self.paths.database)
        self.artifacts = ArtifactService(self.database, self.paths)
        self.sessions = SessionService(self.database)
        self.film = self.sessions.create("Film", workflow_kind="voiceover")

    def file(self, role, size=1000, *, days=0, parents=(), project=None, kind="audio", **metadata):
        project = project or self.film
        path = (
            self.paths.sessions / project.storage_key / "files" / f"{role}-{utcnow().timestamp()}"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
        artifact = self.artifacts.register(
            path,
            kind=kind,
            role=role,
            session_id=project.id,
            parent_ids=list(parents),
            metadata=metadata,
        )
        with self.database.session() as session:
            created = utcnow() - timedelta(days=days)
            session.execute(
                update(Artifact).where(Artifact.id == artifact.id).values(created_at=created)
            )
            artifact = session.get(Artifact, artifact.id)
            session.expunge(artifact)
        return artifact

    def there(self, artifact) -> bool:
        with self.database.snapshot_session() as session:
            state = session.scalar(select(Artifact.state).where(Artifact.id == artifact.id))
        there = self.paths.managed_path(artifact.relative_path).exists()
        assert there == (state != "deleted")
        return there

    def job(self, project=None):
        project = project or self.film
        return JobQueue(self.database).enqueue("export.create", {}, session_id=project.id)


@pytest.fixture
def library(tmp_path):
    library = Library(tmp_path)
    yield library
    library.database.dispose()


@pytest.fixture
def client(library):
    tokens = BootstrapTokenStore()
    launch = tokens.issue()
    app = create_app(
        data_root=library.paths.root,
        testing=True,
        bootstrap_tokens=tokens,
        background_maintenance=False,
    )
    client = app.test_client()
    signed_in = client.post("/api/v1/auth/bootstrap", json={"token": launch}).get_json()
    client.environ_base["HTTP_X_CSRF_TOKEN"] = signed_in["csrf_token"]
    yield client
    app.extensions["pandrator"]["database"].dispose()


def groups(answer):
    return {group["kind"]: group["bytes"] for group in answer["groups"]}


def test_a_project_says_what_takes_its_space(library, client):
    source = library.file("upload", 5000, kind="video")
    with library.database.session() as session:
        session.add(
            SourceAsset(
                workspace_id=source.workspace_id,
                artifact_id=source.id,
                display_name="film.mp4",
                kind="video",
            )
        )
    library.file("generation_take", 10)
    library.file("generation_take", 20)
    library.file("soundtrack_master", 3000)
    library.file("assembled_audio", 400)
    library.file("export", 700, kind="export")
    library.file("transcription", 1, kind="json")
    gone = library.file("export_audio", 900)
    library.artifacts.remove_output(library.film.id, gone.id)

    space = client.get(f"/api/v1/sessions/{library.film.id}/space").get_json()

    assert groups(space) == {
        "working": 3000,
        "joined": 400,
        "exports": 700,
        "recordings": 30,
        "sources": 5000,
        "other": 1,
    }
    assert space["bytes"] == 9131
    assert [group["kind"] for group in space["groups"] if group["can_be_made_again"]] == [
        "working",
        "joined",
    ]
    assert client.get("/api/v1/project-sizes").get_json() == {"sizes": {library.film.id: 9131}}


def test_clearing_removes_only_what_can_be_made_again(library, client):
    joined = library.file("assembled_audio", 400)
    soundtrack = library.file("soundtrack_master", 3000, parents=[joined.id])
    preview = library.file("mix_preview", 50, parents=[joined.id])
    film = library.file("export", 700, kind="export", parents=[joined.id])
    other = library.sessions.create("Other film", workflow_kind="voiceover")
    elsewhere = library.file("soundtrack_master", 3000, project=other)
    url = f"/api/v1/sessions/{library.film.id}/space/clear"

    answer = client.post(url, json={"kind": "working"}).get_json()

    assert (answer["freed_bytes"], answer["kept"]) == (3050, 0)
    assert groups(answer["space"]) == {"joined": 400, "exports": 700}
    assert not library.there(soundtrack) and not library.there(preview)
    assert library.there(joined) and library.there(film) and library.there(elsewhere)

    answer = client.post(url, json={"kind": "joined"}).get_json()

    assert answer["freed_bytes"] == 400
    assert not library.there(joined) and library.there(film)
    assert client.post(url, json={"kind": "exports"}).status_code == 422


def test_nothing_is_cleared_while_a_job_of_the_project_may_read_it(library, client):
    soundtrack = library.file("soundtrack_master", days=30)
    library.job()

    answer = client.post(
        f"/api/v1/sessions/{library.film.id}/space/clear", json={"kind": "working"}
    )

    assert answer.status_code == 409
    assert "still running" in answer.get_json()["error"]["message"]
    assert remove_unused_working_files(library.database, library.paths, 30) == 0
    assert library.there(soundtrack)


def test_a_project_keeps_the_last_two_soundtracks_of_each_way_of_mixing(library):
    mixed, voice_only = {"audio_mode": "mixed"}, {"audio_mode": "dubbing_only"}
    made = [
        library.file("soundtrack_master", days=days, soundtrack=soundtrack)
        for days, soundtrack in ((4, mixed), (3, voice_only), (2, mixed), (0, mixed))
    ]

    remove_earlier_soundtracks(library.database, library.paths, made[-1])

    assert [library.there(item) for item in made] == [False, True, True, True]


def test_the_daily_pass_leaves_what_is_new_or_in_use(library):
    old = library.file("soundtrack_master", days=8)
    new = library.file("soundtrack_master", days=6)
    preview = library.file("source_video_preview", days=60, kind="video")
    quiet = library.sessions.create("Quiet film", workflow_kind="voiceover")
    quiet_preview = library.file("source_video_preview", days=60, project=quiet, kind="video")
    with library.database.session() as session:
        session.execute(
            update(SessionRecord)
            .where(SessionRecord.id == quiet.id)
            .values(updated_at=utcnow() - timedelta(days=60))
        )

    assert remove_unused_working_files(library.database, library.paths, 30) == 2000

    kept = [library.there(item) for item in (old, new, preview, quiet_preview)]
    assert kept == [False, True, True, False]


def test_a_comparison_is_listed_and_goes_with_its_description(library, client):
    comparison = library.file("comparison_export.audio", 500)
    described = library.file("comparison_export.manifest", 5, kind="json", parents=[comparison.id])

    listed = client.get(
        f"/api/v1/artifacts?session_id={library.film.id}&output_only=true"
    ).get_json()["items"]
    assert [item["id"] for item in listed] == [comparison.id]

    assert (
        client.delete(f"/api/v1/sessions/{library.film.id}/outputs/{comparison.id}").status_code
        == 200
    )
    assert not library.there(comparison) and not library.there(described)
    with library.database.snapshot_session() as session:
        assert session.scalars(select(Artifact.id).where(Artifact.state != "deleted")).all() == []


def test_adding_up_the_sizes_does_not_read_the_files_details(library, client):
    asked = []

    def note(_connection, _cursor, statement, parameters, *_rest):
        if "sum(coalesce(artifacts.size_bytes" in statement:
            asked.append((statement, parameters))

    engine = client.application.extensions["pandrator"]["database"].engine
    event.listen(engine, "before_cursor_execute", note)
    try:
        client.get("/api/v1/project-sizes")
        client.get(f"/api/v1/sessions/{library.film.id}/space")
    finally:
        event.remove(engine, "before_cursor_execute", note)

    assert len(asked) == 2
    with library.database.engine.connect() as connection:
        for statement, parameters in asked:
            plan = connection.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", parameters).all()
            files = [step[3] for step in plan if " artifacts " in f"{step[3]} "]
            assert files and all("COVERING INDEX" in step for step in files), plan
