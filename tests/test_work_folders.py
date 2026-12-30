"""Folders for work in progress stay while somebody works in them, and go when their program was ended."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from pandrator.runtime.work_folders import WorkFolder, abandoned
from pandrator.web.db.database import Database
from pandrator.web.db.maintenance import apply_retention, remove_abandoned_work
from pandrator.web.db.models import Artifact, Project
from pandrator.web.sessions.sessions import SessionService
from tests.web_test_support import prepare_web_test_data_root

PROGRAM = """
import sys
from pathlib import Path
from pandrator.runtime.work_folders import WorkFolder
folder = WorkFolder("delivery", Path(sys.argv[1]))
Path(folder.name, "film.mp4").write_bytes(b"half a film")
print(folder.name, flush=True)
sys.stdin.read()
"""


def _age(folder: Path, days: float = 2) -> None:
    """As if nothing in it had changed for a while."""
    then = time.time() - days * 24 * 3600
    for path in (*folder.rglob("*"), folder):
        os.utime(path, (then, then))


@pytest.fixture
def library(tmp_path):
    paths = prepare_web_test_data_root(tmp_path)
    database = Database(paths.database)
    yield database, paths
    database.dispose()


def test_a_folder_is_abandoned_when_its_program_was_ended(tmp_path):
    session = tmp_path / "sessions" / "film"
    session.mkdir(parents=True)
    with subprocess.Popen(
        [sys.executable, "-c", PROGRAM, str(session)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    ) as program:
        assert program.stdout is not None
        folder = Path(program.stdout.readline().strip())
        assert folder.is_dir()
        # However long it takes: the lock says that somebody is there.
        _age(folder, days=30)
        assert list(abandoned(tmp_path)) == []

        program.kill()
        program.wait(30)
    assert list(abandoned(tmp_path)) == [folder]


def test_a_finished_folder_removes_itself(tmp_path):
    with WorkFolder("assembly", tmp_path) as name:
        Path(name, "part.wav").write_bytes(b"sound")
        assert list(abandoned(tmp_path)) == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "name",
    [
        ".delivery-ab12cd34",
        ".assembly-3f2a-ab12cd34",
        ".assembly-stream-ab12cd34",
        ".legacy_book-video-ab12cd34",
        ".fork-preparation-0b0f8c1e-6a50-4f5c-9d34-0c5f9a2f7e11",
        ".bundle-stage-ab12cd34",
        ".staging/comparison-export-ab12cd34",
        "cloud-stt-ab12cd34",
    ],
)
def test_a_folder_without_a_lock_is_abandoned_after_a_quiet_day(tmp_path, name):
    folder = tmp_path / "sessions" / name
    (folder / "inside").mkdir(parents=True)
    (folder / "inside" / "film.mp4").write_bytes(b"film")
    _age(folder)
    assert list(abandoned(tmp_path)) == [folder]

    (folder / "inside" / "film.mp4").write_bytes(b"a little more")
    assert list(abandoned(tmp_path)) == []


def test_only_folders_that_hold_nothing_of_the_library_are_removed(library):
    database, paths = library
    copies = paths.artifacts / "project-copies" / "copy-1"
    for attempt in ("attempt-finished", "attempt-stopped1"):
        (copies / attempt).mkdir(parents=True)
        (copies / attempt / "film.mp4").write_bytes(b"film")
        _age(copies / attempt)
    exports = paths.sessions / "film" / "exports"
    exports.mkdir(parents=True)
    (exports / "film.mp4").write_bytes(b"film")
    _age(exports)
    project = SessionService(database).create("Film")
    with database.session() as session:
        owner = session.get(Project, project.project_id)
        assert owner is not None
        session.add(
            Artifact(
                workspace_id=owner.workspace_id,
                project_id=owner.id,
                session_id=project.id,
                role="source",
                kind="video",
                relative_path="artifacts/project-copies/copy-1/attempt-finished/film.mp4",
                size_bytes=4,
            )
        )

    assert remove_abandoned_work(database, paths) == 1
    assert [path.name for path in copies.iterdir()] == ["attempt-finished"]
    assert (exports / "film.mp4").is_file()
    assert remove_abandoned_work(database, paths) == 0


def test_the_files_that_uploads_are_locked_with_outlast_the_old_history(library):
    database, paths = library
    locks = paths.temporary / "upload-locks"
    locks.mkdir(parents=True)
    old = [locks / "session-1.lock", paths.temporary / "forgotten.wav"]
    old.append(paths.root / "sounds" / "staging" / "sound-generate-1.wav")
    old[-1].parent.mkdir(parents=True)
    for path in old:
        path.write_bytes(b"0")
        os.utime(path, (0, 0))

    assert apply_retention(database, paths, 30)["files"] == 2
    assert [path.is_file() for path in old] == [True, False, False]


def test_a_folder_behind_a_link_is_left_alone(tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "film.mp4").write_bytes(b"film")
    _age(elsewhere)
    root = tmp_path / "library"
    root.mkdir()
    try:
        (root / ".delivery-ab12cd34").symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        pytest.skip("This account may not make links.")
    assert list(abandoned(root)) == []
    shutil.rmtree(root)
    assert (elsewhere / "film.mp4").is_file()
