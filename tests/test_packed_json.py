"""Large copies inside JSON columns are stored packed and read as if they were not."""

from __future__ import annotations

import ast
import json
import re
import threading
from pathlib import Path

import pytest
from sqlalchemy import Column, Integer, MetaData, Table, create_engine, func, select, text

from pandrator.web.db import models as m
from pandrator.web.db.database import Database
from pandrator.web.db.packed_json import PACKED_NAMES, PackedJSON, pack, unpack
from pandrator.web.db.packing import pack_old_rows, packed_columns
from tests.web_test_support import prepare_web_test_data_root

WEB = Path(__file__).resolve().parents[1] / "pandrator" / "web"
CONFIGS = {f"provider-{index}": {"address": "http://127.0.0.1", "n": index} for index in range(80)}


def _table(kind: PackedJSON):
    engine = create_engine("sqlite://")
    table = Table(
        "things",
        MetaData(),
        Column("id", Integer, primary_key=True),
        Column("value", kind),
    )
    table.create(engine)
    return engine, table


@pytest.mark.parametrize("words", ["Zażółć gęślą jaźń", "\ud800 half a character", "汉字"])
def test_what_is_written_is_read(words):
    value = {
        "name": words,
        "provider_configs": CONFIGS,
        "tts": {"service": "XTTS", "provider_configs": {**CONFIGS, "words": words}},
        "stage_settings": {"generate_audio": {"tts": {"provider_configs": CONFIGS}}},
        "a list": [{"provider_configs": CONFIGS}],
        "lineage": None,
    }
    before = json.dumps(value)
    engine, table = _table(PackedJSON())
    with engine.begin() as connection:
        connection.execute(table.insert(), [{"value": value}, {"value": {}}, {"value": None}])
        found = connection.scalars(select(table.c.value).order_by(table.c.id)).all()
        stored = connection.scalar(text("SELECT value FROM things WHERE id = 1"))
        service = connection.scalar(
            select(table.c.value["tts"]["service"].as_string()).where(table.c.id == 1)
        )
        # A query may want a single part of it.
        parts = connection.execute(
            select(table.c.value["provider_configs"], table.c.value["tts"]).where(table.c.id == 1)
        ).one()
    assert found == [value, {}, None]
    assert tuple(parts) == (CONFIGS, value["tts"])
    assert json.dumps(value) == before, "the caller's own object was changed"
    assert service == "XTTS"
    assert len(stored) < len(before) / 2
    assert stored.count("$packed") == 3


def test_a_value_packed_as_a_whole_keeps_beside_it_what_sql_reads():
    value = {"schema_version": 1, "risk_flags": ["long"], "source_cues": [{"text": "a" * 900}]}
    engine, table = _table(PackedJSON(whole=True, beside=("risk_flags",)))
    with engine.begin() as connection:
        connection.execute(table.insert(), [{"value": value}, {"value": [value] * 9}])
        flags = connection.scalar(
            select(func.json_array_length(func.json_extract(table.c.value, "$.risk_flags")))
        )
        whole, several = connection.scalars(select(table.c.value).order_by(table.c.id)).all()
    assert (whole, several) == (value, [value] * 9)
    assert list(whole) == list(value), "the order of the names decides nothing, but stays"
    assert flags == 1


def test_short_values_stay_as_they_are():
    assert pack({"a": 1}) == {"a": 1}
    assert pack([]) == []
    assert unpack({"a": 1}) == {"a": 1}


def test_data_cannot_pretend_to_be_packed():
    pretending = {"$packed": "eJwDAAAAAAE="}
    with pytest.raises(ValueError, match="not a name"):
        pack(pretending)
    engine, table = _table(PackedJSON())
    with engine.begin() as connection:
        with pytest.raises(Exception, match="not a name"):
            connection.execute(table.insert(), {"value": {"provider_configs": pretending}})
        # Anywhere else it is a name like any other and is given back.
        connection.execute(table.insert(), {"value": {"note": pretending}})
        assert connection.scalar(select(table.c.value)) == {"note": pretending}


def test_values_written_today_can_be_read_for_ever():
    """The common text is a part of the format; a library holds what was written with it."""
    written = {"$packed": ("eD9872mvIzlLYstQ5ohcAc0n7vn5KQq5+UV5wBpOTwkUYWj2AgATLCp5")}
    assert unpack(written) == {
        "schema_version": 1,
        "origin": "automatic",
        "source_cues": [{"reference": 7, "display_text": "Good morning."}],
        "risk_flags": [],
    }


def test_no_statement_reads_into_a_packed_value():
    """SQL finds only the packed text there, and says nothing about it."""
    path = re.compile(r"\$\.(?:[a-z_]+\.)*(" + "|".join(PACKED_NAMES) + r")\b")
    found = []
    for file in sorted(WEB.rglob("*.py")):
        if "migrations" in file.parts:
            continue
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                named = path.search(node.value)
            elif isinstance(node, ast.Subscript) and "_json" in ast.unparse(node.value):
                # Model.column_json["name"], where a row would be row.column_json["name"].
                of_a_class = re.match(r"(?:\w+\.)?[A-Z]\w+\.\w+_json\b", ast.unparse(node.value))
                key = node.slice.value if isinstance(node.slice, ast.Constant) else None
                named = of_a_class and key in PACKED_NAMES
            else:
                continue
            if named:
                found.append(f"{file.relative_to(WEB).as_posix()}:{ast.unparse(node)}")
    # This one unpacks what it gets.
    assert found == [
        "plans/speech_boundaries.py:'$.speech_boundary_keys'",
        "plans/speech_boundaries.py:'$.speech_boundaries'",
    ]


@pytest.fixture
def library(tmp_path):
    database = Database(prepare_web_test_data_root(str(tmp_path)).database)
    yield database
    database.dispose()


def _old_jobs(database: Database, count: int, **values: object) -> None:
    """Jobs as earlier versions stored them."""
    with database.session() as session:
        team = m.Workspace(id=m.new_id(), kind="team", name="A library")
        session.add(team)
        session.flush()
        session.add_all(
            m.Job(kind="old", workspace_id=team.id, payload_json={}) for _ in range(count)
        )
        session.flush()
        session.execute(
            text("UPDATE jobs SET payload_json = :value"),
            {"value": json.dumps({"provider_configs": CONFIGS, "text": "a", **values})},
        )


def _stored(database: Database) -> list[str]:
    with database.session() as session:
        return list(session.scalars(text("SELECT payload_json FROM jobs ORDER BY rowid")))


def test_what_earlier_versions_stored_is_packed_once(library):
    _old_jobs(library, 1100)
    with library.session() as session:
        before = session.execute(select(m.Job.id, m.Job.payload_json, m.Job.updated_at)).all()
    size = sum(map(len, _stored(library)))
    freed = pack_old_rows(library)
    assert freed > size / 2
    assert size - sum(map(len, _stored(library))) == freed
    with library.session() as session:
        after = session.execute(select(m.Job.id, m.Job.payload_json, m.Job.updated_at)).all()
    assert after == before
    assert pack_old_rows(library) == 0


def test_packing_stops_when_it_is_told_and_goes_on_there(library, monkeypatch):
    _old_jobs(library, 1100)
    stop = threading.Event()
    stop.set()
    assert pack_old_rows(library, stop) == 0
    assert not any("$packed" in value for value in _stored(library))
    # Time for one batch of the jobs only.
    passes = iter([0.0, *[1.0] * 5, *[9.0] * 9])
    monkeypatch.setattr("pandrator.web.db.packing.time.monotonic", lambda: next(passes))
    columns = [item for item in packed_columns() if item[0] == "jobs"]
    monkeypatch.setattr("pandrator.web.db.packing.packed_columns", lambda: columns)
    monkeypatch.setattr("pandrator.web.db.packing._ROWS", 60)
    pack_old_rows(library, seconds=5)
    packed = ["$packed" in value for value in _stored(library)]
    assert packed == sorted(packed, reverse=True) and 0 < sum(packed) < 1100
    monkeypatch.undo()
    pack_old_rows(library)
    assert all("$packed" in value for value in _stored(library))


def test_packing_writes_a_little_at_a_time_and_lets_others_in(library, monkeypatch):
    _old_jobs(library, 100)
    # As on a disk so busy that every write takes too long.
    monkeypatch.setattr("pandrator.web.db.packing._HOLD_SECONDS", 0)
    turns, written = [], []
    stop = threading.Event()

    def turn(seconds):
        turns.append(seconds)
        written.append(sum("$packed" in value for value in _stored(library)))
        return False

    monkeypatch.setattr(stop, "wait", turn)
    pack_old_rows(library, stop)
    grown = [now - before for before, now in zip([0, *written], written, strict=False)]
    rows = [count for count in grown if count]
    assert rows[0] <= 32 and rows[-1] == 1 and rows == sorted(rows, reverse=True)
    assert written[-1] == 100
    assert min(turns) >= 0.12


def test_packing_leaves_alone_what_somebody_changed_meanwhile(library, monkeypatch):
    from pandrator.web.db import packing

    _old_jobs(library, 2)
    look = packing._next_changes

    def changed_after_the_look(database, table, *place):
        found = look(database, table, *place)
        if table == "jobs" and found[1]:
            with database.session() as session:
                session.execute(text('UPDATE jobs SET payload_json = \'{"text": "new"}\''))
        return found

    monkeypatch.setattr(packing, "_next_changes", changed_after_the_look)
    assert pack_old_rows(library) == 0
    assert _stored(library) == ['{"text": "new"}'] * 2


def test_a_value_that_is_no_json_does_not_stop_the_others(library):
    _old_jobs(library, 3)
    with library.session() as session:
        session.execute(text("UPDATE jobs SET payload_json = '{broken' WHERE rowid = 1"))
    pack_old_rows(library)
    assert ["$packed" in value for value in _stored(library)] == [False, True, True]


def test_the_large_columns_are_packed():
    names = {f"{table}.{column}" for table, column, _kind in packed_columns()}
    assert names == {
        "artifacts.metadata_json",
        "dispatch_batches.input_json",
        "generation_plan_revisions.settings_json",
        "generation_runs.settings_snapshot_json",
        "generation_segments.speech_block_provenance_json",
        "jobs.payload_json",
        "media_edit_plan_revisions.cues_json",
        "workflow_execution_plans.plan_json",
    }
