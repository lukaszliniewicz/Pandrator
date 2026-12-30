"""Backing up a whole library into a folder, and putting a backup in place of the library."""

import json
import os
import re
import sqlite3
import sys
import threading
import time
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from pandrator.runtime import DataPaths
from pandrator.web import cli
from pandrator.web.db.database import Database
from pandrator.web.db.models import AppSetting, Artifact, Job, SessionRecord, utcnow
from pandrator.web.library import backup as backup_module
from pandrator.web.library import contents as contents_module
from pandrator.web.library import restore as restore_module
from pandrator.web.library.backup import back_up_library
from pandrator.web.library.contents import (
    FILES,
    FOLDERS,
    KEYS,
    LEFT_OUT,
    LibraryCopyError,
    Stopped,
    library_files,
    read_contents,
)
from pandrator.web.library.restore import (
    look_at_backup,
    prepare_restore,
    put_in_place,
    replaced_libraries,
    settle_restored_library,
    waiting_restore,
)
from pandrator.web.settings.trash_policy import TRASH_POLICY
from tests.test_project_space import Library
from tests.test_project_space import client as client  # noqa: F401


@pytest.fixture
def library(tmp_path):
    library = Library(tmp_path / "data")
    yield library
    library.database.dispose()


@pytest.fixture
def target(tmp_path):
    return tmp_path / "disk" / "Pandrator"


@pytest.fixture(autouse=True)
def disk(tmp_path):
    (tmp_path / "disk").mkdir()


def save(library, target, **options):
    return back_up_library(library.database, library.paths, str(target), **options)


def open_restored(paths):
    """What the next start does."""
    assert put_in_place(paths)
    database = Database(paths.database)
    assert settle_restored_library(database, paths)
    return database


def texts(paths, **options):
    """The files of a library by name, with what is in them."""
    return {
        name: (paths.root / name).read_bytes()
        for name in library_files(paths, keys=options.get("keys", False))
    }


def test_a_backup_brings_the_library_to_another_computer(library, target, tmp_path):
    source = library.file("upload", 3000, kind="video")
    take = library.file("generation_take", 500)
    voice = library.paths.voices / "anna" / "sample.wav"
    voice.parent.mkdir(parents=True)
    voice.write_bytes(b"Anna")
    twin = library.paths.voices / "anna" / "twin.wav"
    os.link(voice, twin)
    unfinished = library.paths.sessions / ".work-export-abc" / "half.mp4"
    unfinished.parent.mkdir()
    unfinished.write_bytes(b"half")
    library.paths.secrets_file.write_text("{}")

    result = save(library, target)

    copy = target / "library"
    assert not (copy / "secrets.json").exists()
    assert not list(copy.rglob(".work-*")) and not list(target.rglob("*.part"))
    assert result["missing"] == 0
    assert result["files"] == len([path for path in copy.rglob("*") if path.is_file()])
    assert (copy / "voices/anna/twin.wav").samefile(copy / "voices/anna/sample.wav")

    there = DataPaths.from_value(tmp_path / "new").ensure()
    prepare_restore(there, str(target))
    database = open_restored(there)
    assert texts(there) == texts(library.paths)
    assert (there.voices / "anna/twin.wav").samefile(there.voices / "anna/sample.wav")
    with database.snapshot_session() as session:
        assert session.get(SessionRecord, library.film.id).name == "Film"
        assert {source.id, take.id} <= set(session.scalars(select(Artifact.id)))
    database.dispose()
    # Nothing of the exchange is left, and the empty library that was there is beside it.
    assert not (there.root / "restore").exists() and len(replaced_libraries(there)) == 1


def test_a_second_backup_copies_only_what_is_new(library, target, monkeypatch):
    kept, changed, deleted = (library.file(role, 700) for role in ("upload", "x", "y"))
    save(library, target)
    copied = []
    copy_file = backup_module.copy_file

    def counting(source, place, **options):
        copied.append(source.relative_to(library.paths.root).as_posix())
        return copy_file(source, place, **options)

    monkeypatch.setattr(backup_module, "copy_file", counting)
    new = library.file("generation_take", 300)
    path = library.paths.managed_path(changed.relative_path)
    path.write_bytes(b"other")
    library.paths.managed_path(deleted.relative_path).unlink()
    with library.database.immediate_session() as session:
        session.get_one(Artifact, deleted.id).state = "deleted"

    save(library, target)

    assert sorted(copied) == sorted((new.relative_path, changed.relative_path))
    copy = target / "library"
    assert (copy / changed.relative_path).read_bytes() == b"other"
    assert (copy / kept.relative_path).is_file() and not (copy / deleted.relative_path).exists()


def test_a_file_the_library_has_lost_stays_in_the_backup(library, target, tmp_path):
    lost = library.file("upload", 700)
    save(library, target)
    path = library.paths.managed_path(lost.relative_path)
    path.unlink()

    assert save(library, target)["missing"] == 1

    prepare_restore(library.paths, str(target))
    library.database.dispose()
    open_restored(library.paths).dispose()
    assert path.read_bytes() == b"x" * 700


def test_an_interrupted_backup_leaves_the_one_before_and_goes_on_from_there(
    library, target, tmp_path, monkeypatch
):
    changed = library.file("upload", 700)
    save(library, target)
    before = look_at_backup(str(target))[1]
    library.paths.managed_path(changed.relative_path).write_bytes(b"other")
    new = [library.file(f"role-{index}", 300) for index in range(3)]
    stop = threading.Event()

    def stop_in_the_end(stage, done, total):
        if stage == "database":
            stop.set()

    with pytest.raises(Stopped):
        save(library, target, report=stop_in_the_end, stop=stop)
    assert look_at_backup(str(target))[1] == before
    there = DataPaths.from_value(tmp_path / "new").ensure()
    prepare_restore(there, str(target))

    monkeypatch.setattr(backup_module, "copy_file", None)
    save(library, target)
    copy = target / "library"
    assert (copy / changed.relative_path).read_bytes() == b"other"
    assert all((copy / file.relative_path).is_file() for file in new)
    assert sorted(path.name for path in target.iterdir()) == ["library", "pandrator-library.json"]


def test_a_backup_that_ends_while_it_takes_its_place_is_finished_later(
    library, target, monkeypatch
):
    changed, deleted = library.file("upload", 700), library.file("x", 100)
    save(library, target)
    library.paths.managed_path(changed.relative_path).write_bytes(b"other")
    library.paths.managed_path(deleted.relative_path).unlink()
    with library.database.immediate_session() as session:
        session.get_one(Artifact, deleted.id).state = "deleted"
    monkeypatch.setattr(backup_module, "finish_interrupted", lambda folder: None)
    save(library, target)
    monkeypatch.undo()

    _folder, contents = look_at_backup(str(target))

    copy = target / "library"
    assert (copy / changed.relative_path).read_bytes() == b"other"
    assert set(contents.files) == {
        path.relative_to(copy).as_posix() for path in copy.rglob("*") if path.is_file()
    }


@pytest.mark.parametrize("fault", ["missing", "changed"])
def test_a_damaged_backup_touches_nothing(library, target, fault):
    file = library.file("upload", 700)
    save(library, target)
    copy = target / "library" / file.relative_path
    if fault == "missing":
        copy.unlink()
    else:
        copy.write_bytes(b"y" * 700)

    with pytest.raises(LibraryCopyError, match=re.escape(file.relative_path)):
        prepare_restore(library.paths, str(target))

    assert waiting_restore(library.paths) is None and not put_in_place(library.paths)
    assert not (library.paths.root / "restore").exists() and library.there(file)


@pytest.mark.parametrize("name", ["../mine.txt", "sessions/../../mine.txt", "{folder}/mine.txt"])
@pytest.mark.parametrize("part", ["files", "remove"])
@pytest.mark.parametrize("which", ["pandrator-library.json", "next.json"])
def test_a_list_names_only_files_of_a_library(library, target, which, part, name):
    library.file("upload", 700)
    save(library, target)
    mine = target.parent / "mine.txt"
    mine.write_text("mine")
    listed = json.loads((target / "pandrator-library.json").read_text())
    name = name.format(folder=target.parent.as_posix())
    if part == "files":
        listed["files"][name] = [4, 0, "0" * 64]
    else:
        listed["remove"] = [name]
    (target / (backup_module._NEXT if which == "next.json" else which)).write_text(
        json.dumps(listed)
    )

    with pytest.raises(LibraryCopyError, match="cannot be read"):
        prepare_restore(library.paths, str(target))

    assert mine.read_text() == "mine"
    assert not (library.paths.root / "restore").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="Links need a permission there.")
def test_a_link_in_a_backup_does_not_lead_out_of_it(library, target):
    save(library, target)
    elsewhere = target.parent / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "mine.txt").write_text("mine")
    (target / "library" / "sounds").symlink_to(elsewhere)
    listed = json.loads((target / "pandrator-library.json").read_text())
    listed["remove"] = ["sounds/mine.txt"]
    (target / backup_module._NEXT).write_text(json.dumps(listed))

    with pytest.raises(LibraryCopyError, match="leads out"):
        look_at_backup(str(target))

    assert (elsewhere / "mine.txt").read_text() == "mine"


def test_a_backup_of_a_newer_version_is_refused(library, target):
    save(library, target)
    path = target / "pandrator-library.json"
    contents = read_contents(path)
    assert contents is not None
    contents.schema = "9999_of_tomorrow"
    contents.write(path)

    with pytest.raises(LibraryCopyError, match="newer"):
        prepare_restore(library.paths, str(target))


def test_an_exchange_goes_on_wherever_it_was_interrupted(library, target, tmp_path, monkeypatch):
    library.file("upload", 700)
    save(library, target, keys=True)
    replace = os.replace
    moves = 0
    for ends_at in range(1, 100):
        paths = DataPaths.from_value(tmp_path / f"new-{ends_at}").ensure()
        (paths.root / "sounds").mkdir()
        (paths.uploads / "old.txt").write_text("old")
        paths.database.write_bytes(b"")
        prepare_restore(paths, str(target))
        moves = 0

        def ending(source, place, ends_at=ends_at):
            nonlocal moves
            moves += 1
            if moves == ends_at:
                raise KeyboardInterrupt
            replace(source, place)

        monkeypatch.setattr(restore_module.os, "replace", ending)
        try:
            put_in_place(paths)
        except KeyboardInterrupt:
            pass
        monkeypatch.setattr(restore_module.os, "replace", replace)
        if moves < ends_at:
            break
        paths.ensure()
        put_in_place(paths)
        assert texts(paths) == texts(library.paths), ends_at
        (aside,) = replaced_libraries(paths)
        assert (paths.root / aside / "uploads/old.txt").read_text() == "old"
    assert moves > 10


def test_the_exchange_waits_while_a_program_has_the_library_open(library, target):
    save(library, target)
    prepare_restore(library.paths, str(target))
    library.database.dispose()
    with closing(sqlite3.connect(library.paths.database)) as other:
        other.execute("PRAGMA journal_mode = WAL")
        other.execute("SELECT count(*) FROM jobs").fetchone()
        assert not put_in_place(library.paths)
        waiting = waiting_restore(library.paths)
        assert waiting is not None and "open" in waiting["error"]
    open_restored(library.paths).dispose()


def test_what_was_under_way_does_not_go_on_by_itself(library, target):
    export = library.file("export", 900)
    take = library.file("generation_take", 500)
    job = library.job()
    trashed = library.sessions.create("Old", workflow_kind="voiceover")
    long_ago = utcnow() - timedelta(days=400)
    with library.database.immediate_session() as session:
        session.add(AppSetting(key=TRASH_POLICY, value_json={"days": 30}))
        session.get_one(SessionRecord, trashed.id).purge_after = long_ago
    result = save(library, target, work_only=True)
    assert not (target / "library" / export.relative_path).exists()
    assert result["work_only"] and (target / "library" / take.relative_path).is_file()

    prepare_restore(library.paths, str(target))
    library.database.dispose()
    database = open_restored(library.paths)

    with database.snapshot_session() as session:
        assert session.get_one(Job, job.id).status == "canceled"
        assert session.get_one(Artifact, export.id).state == "deleted"
        assert session.get_one(Artifact, take.id).state != "deleted"
        after = session.get_one(SessionRecord, trashed.id).purge_after
        assert after.replace(tzinfo=None) > (utcnow() + timedelta(days=29)).replace(tzinfo=None)
    database.dispose()


def test_where_a_backup_goes(library, target, tmp_path, monkeypatch):
    with pytest.raises(LibraryCopyError, match="library itself"):
        save(library, library.paths.root / "sessions" / "backup")
    with pytest.raises(LibraryCopyError, match="connected"):
        save(library, tmp_path / "gone" / "backup")
    with pytest.raises(LibraryCopyError, match="whole path"):
        save(library, "backup")
    # A folder with other things in it gets one more for the backup, the next time too.
    full = tmp_path / "disk"
    (full / "photos").mkdir()
    for _ in range(2):
        assert save(library, full)["folder"] == str(full / "Pandrator backup")

    other = Library(tmp_path / "other")
    with pytest.raises(LibraryCopyError, match="another library"):
        save(other, full)
    other.database.dispose()

    # The disk is not connected: the empty folder where it usually is must not be filled.
    (full / "Pandrator backup").rename(tmp_path / "away")
    with pytest.raises(LibraryCopyError, match="no longer there"):
        save(library, full)
    assert save(library, full)["files"]

    monkeypatch.setattr(
        backup_module.shutil, "disk_usage", lambda path: type("Usage", (), {"free": 1000})
    )
    with pytest.raises(LibraryCopyError, match="are free"):
        save(library, target)


def test_every_folder_of_the_program_is_in_a_backup_or_left_out_on_purpose():
    code = Path(cli.__file__).parents[1]
    named = {
        name
        for path in code.rglob("*.py")
        for name in re.findall(
            r"(?:paths|self)\.root ?/ ?f?\"([^\"/{]+)", path.read_text(encoding="utf-8")
        )
    }
    known = {
        contents_module.DATABASE,
        *FOLDERS,
        *FILES,
        *KEYS,
        *LEFT_OUT,
    }
    assert named - known == set()


def wait(client):
    state = None
    for _ in range(200):
        state = client.get("/api/v1/library-copies").get_json()
        if state["running"] is None:
            return state
        time.sleep(0.05)
    raise AssertionError(state)


def test_the_page_backs_up_and_prepares_a_restore(library, client, target):  # noqa: F811
    library.file("upload", 700)
    answer = client.post("/api/v1/library-copies/backup", json={"folder": str(target)})
    assert answer.status_code == 202, answer.get_json()
    state = wait(client)
    assert state["error"] is None and state["last_backup"]["folder"] == str(target)

    folder = {"folder": str(target)}
    seen = client.post("/api/v1/library-copies/look", json=folder).get_json()
    assert seen["projects"] == 1 and seen["bytes"] == state["last_backup"]["bytes"]
    assert client.post("/api/v1/library-copies/restore", json=folder).status_code == 202
    assert wait(client)["waiting_restore"]["folder"] == str(target)
    given_up = client.post("/api/v1/library-copies/stop").get_json()
    assert given_up["waiting_restore"] is None

    refused = client.post("/api/v1/library-copies/look", json={"folder": str(target / "x")})
    assert refused.status_code == 409 and "no complete backup" in str(refused.get_json())
    assert client.delete("/api/v1/library-copies/replaced/sessions").status_code == 404


def test_the_commands_back_up_and_restore(library, target, capsys):
    library.file("upload", 700)
    library.database.dispose()
    root = ["--data-dir", str(library.paths.root), "--json", "library"]
    assert cli.main([*root, "backup", str(target), "--work-only"]) == 0
    assert json.loads(capsys.readouterr().out)["work_only"]
    assert cli.main([*root, "restore", str(target)]) == 0
    assert json.loads(capsys.readouterr().out)["in_place"]
    assert len(replaced_libraries(library.paths)) == 1
    assert cli.main([*root, "restore", str(target / "nothing")]) == 2
