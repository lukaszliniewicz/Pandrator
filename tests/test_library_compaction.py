"""The library's file becomes smaller when somebody asks for it, at the next start."""

from __future__ import annotations

import sqlite3
from collections import namedtuple
from contextlib import closing

import pytest
from sqlalchemy import delete, func, select

from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.db import compaction
from pandrator.web.db import models as m
from pandrator.web.db.compaction import ask_for_compaction, compact_if_asked, library_file
from pandrator.web.db.database import Database
from tests.web_test_support import prepare_web_test_data_root


@pytest.fixture
def library(tmp_path):
    """A library of which most is unused."""
    paths = prepare_web_test_data_root(tmp_path)
    database = Database(paths.database)
    with database.session() as session:
        session.add_all(
            m.AppSetting(key=f"filler.{number}", value_json={"text": "x" * 4000})
            for number in range(2000)
        )
    with database.session() as session:
        session.execute(
            delete(m.AppSetting).where(
                m.AppSetting.key.like("filler.%"), m.AppSetting.key != "filler.7"
            )
        )
    yield database, paths
    database.dispose()


def rows(database: Database) -> dict[str, int]:
    with database.session() as session:
        return {
            table.name: session.scalar(select(func.count()).select_from(table)) or 0
            for table in m.Base.metadata.sorted_tables
        }


def test_the_file_is_written_anew_once_when_asked_for(library):
    database, paths = library
    size = library_file(database, paths)
    assert size["unused_bytes"] > size["bytes"] / 2 and size["enough_room"]
    assert compact_if_asked(paths) == 0

    before = rows(database)
    ask_for_compaction(database, True)
    ask_for_compaction(database, True)
    assert library_file(database, paths)["compact_at_next_start"]
    database.dispose()
    assert compact_if_asked(paths) >= size["unused_bytes"] * 0.9

    after = library_file(database, paths)
    assert after["unused_bytes"] == 0 and not after["compact_at_next_start"]
    assert after["bytes"] == paths.database.stat().st_size
    # What the packing remembers is a row of its own.
    changed = {name: count for name, count in rows(database).items() if count != before[name]}
    assert set(changed) <= {"app_settings"}
    with database.session() as session:
        assert session.get_one(m.AppSetting, "filler.7").value_json == {"text": "x" * 4000}
    assert not list(paths.temporary.glob("etilqs*"))
    assert compact_if_asked(paths) == 0


def test_the_wish_can_be_taken_back(library):
    database, paths = library
    ask_for_compaction(database, True)
    ask_for_compaction(database, False)
    assert compact_if_asked(paths) == 0
    assert library_file(database, paths)["unused_bytes"] > 0


def test_without_room_the_library_stays_as_it_is(library, monkeypatch):
    database, paths = library
    ask_for_compaction(database, True)
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(compaction.shutil, "disk_usage", lambda _path: usage(10, 9, 1))
    assert compact_if_asked(paths) == 0
    size = library_file(database, paths)
    assert size["unused_bytes"] > 0 and not size["enough_room"]
    # A start that cannot do it does not try at every start from now on.
    assert not size["compact_at_next_start"]


def test_a_failure_leaves_a_library_that_opens(library, monkeypatch):
    database, paths = library
    ask_for_compaction(database, True)

    def broken(_paths):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(compaction, "_compact", broken)
    assert compact_if_asked(paths) == 0
    with database.session() as session:
        assert session.get_one(m.AppSetting, "filler.7").value_json


def test_sqlite_puts_its_copy_where_it_is_told(tmp_path):
    """The system's folder for temporary files may lie in memory."""
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute(f"PRAGMA temp_store_directory = '{tmp_path}'")
        try:
            kept = connection.execute("PRAGMA temp_store_directory").fetchone()
        finally:
            connection.execute("PRAGMA temp_store_directory = ''")
    assert kept == (str(tmp_path),)


def test_an_administrator_asks_over_http(tmp_path):
    prepare_web_test_data_root(tmp_path)
    tokens = BootstrapTokenStore()
    launch = tokens.issue()
    app = create_app(
        data_root=tmp_path, testing=True, bootstrap_tokens=tokens, background_maintenance=False
    )
    client = app.test_client()
    signed_in = client.post("/api/v1/auth/bootstrap", json={"token": launch}).get_json()
    headers = {"X-CSRF-Token": signed_in["csrf_token"]}
    path = "/api/v1/library-file"
    try:
        assert client.get(path).get_json()["compact_at_next_start"] is False
        answer = client.put(path, json={"compact_at_next_start": True}, headers=headers)
        assert answer.status_code == 200 and answer.get_json()["compact_at_next_start"] is True
        assert client.put(path, json={}, headers=headers).status_code == 422
        assert app.test_client().get(path).status_code == 401
    finally:
        app.extensions["pandrator"]["database"].dispose()
