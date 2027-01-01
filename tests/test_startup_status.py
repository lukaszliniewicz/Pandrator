"""The starting server's own record of what it is doing, and a killed upgrade.

The record is what a progress page and a waiting worker read while the server
migrates its database; the kill test proves that a migration stopped at any
step leaves a database the next start finishes with the same data.
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import psutil
import pytest

from pandrator.runtime import DataPaths, startup_status
from pandrator.web.db import database
from pandrator.web.db.database import SCHEMA_HEAD, upgrade_database

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/schema-0089-cast-book.sql.gz"
STEPS_BETWEEN_0089_AND_HEAD = 16
KILLED_STEPS = (
    "0090_revision_block_lists",
    "0092_block_content_hash",
    "0093_performance_plan_entries",
)
COUNTED_TABLES = (
    "generation_segments",
    "generation_revision_blocks",
    "generation_block_parents",
    "performance_entries",
    "performance_plan_entries",
)


@pytest.fixture
def reporter(tmp_path: Path):
    """An active reporter on a data folder of its own, stopped afterwards."""

    startup_status._reset()
    paths = DataPaths.from_value(tmp_path).ensure()
    startup_status.activate(paths)
    try:
        yield paths
    finally:
        startup_status.finish()
        startup_status._reset()


def restore_0089(paths: DataPaths) -> Path:
    """Put the recorded 0089 database into a data folder as its web database."""

    dump = gzip.decompress(FIXTURE.read_bytes())
    with sqlite3.connect(paths.database) as db:
        db.executescript(dump.decode("utf-8"))
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0089_job_progress_state",
        )
    return paths.database


def data_folder_with_0089(tmp_path: Path, name: str) -> DataPaths:
    """A data folder that takes the marker branch of ``import_legacy_data``."""

    paths = DataPaths.from_value(tmp_path / name).ensure()
    restore_0089(paths)
    paths.migration_marker.write_text(
        json.dumps({"version": 1, "status": "complete"}), encoding="utf-8"
    )
    return paths


def write_record(paths: DataPaths, **changes: Any) -> None:
    record: dict[str, Any] = {
        "schema": 1,
        "pid": os.getpid(),
        "process_created_at": psutil.Process().create_time(),
        "started_at": time.time(),
        "updated_at": time.time(),
        "phase": "migrating",
        "step": None,
        "step_index": None,
        "step_count": None,
        "detail": None,
        "error": None,
    }
    record.update(changes)
    paths.startup_status.write_text(json.dumps(record), encoding="utf-8")


def logger_state() -> dict[str, tuple[int, int]]:
    """Every named logger's level and handler count."""

    return {
        name: (entry.level, len(entry.handlers))
        for name, entry in logging.Logger.manager.loggerDict.items()
        if isinstance(entry, logging.Logger)
    }


def bridge_handlers() -> list[str]:
    return [
        name
        for name, entry in logging.Logger.manager.loggerDict.items()
        if isinstance(entry, logging.Logger)
        and any(isinstance(handler, database._UpgradeLogBridge) for handler in entry.handlers)
    ]


def subprocess_environment() -> dict[str, str]:
    environment = dict(os.environ)
    inherited = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = os.pathsep.join([str(ROOT), inherited]) if inherited else str(ROOT)
    environment["PYTHONNOUSERSITE"] = "1"
    return environment


def migrate_command(paths: DataPaths) -> list[str]:
    return [sys.executable, "-m", "pandrator", "--data-dir", str(paths.root), "migrate"]


def run_migrate(paths: DataPaths, timeout: float = 300) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        migrate_command(paths),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=subprocess_environment(),
    )


def kill_at_step(paths: DataPaths, target: str, timeout: float = 300) -> str | None:
    """Run a migration and kill it as soon as its record names ``target``.

    Returns the step of the last record read before the kill, which on a fast
    machine may be a later step than the target: the kill then still proves
    that the next start finishes the work it interrupted.
    """

    process = subprocess.Popen(
        migrate_command(paths),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
        env=subprocess_environment(),
    )
    landed: str | None = None
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            record = startup_status.read(paths)
            if record is not None and record.get("phase") != startup_status.READY:
                landed = record.get("step")
                if landed == target:
                    break
            if process.poll() is not None:
                break
            time.sleep(0.002)
    finally:
        process.kill()
        process.wait(timeout=60)
    return landed


def database_checks(paths: DataPaths) -> dict[str, int]:
    """T5's assertions on the database and on the record it left behind."""

    with sqlite3.connect(paths.database) as db:
        version = db.execute("SELECT version_num FROM alembic_version").fetchall()
        assert version == [(SCHEMA_HEAD,)]
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        tables = [
            name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        ]
        assert [name for name in tables if name.endswith("_0090")] == []
        assert db.execute(
            "SELECT COUNT(*) FROM generation_segments WHERE content_hash IS NULL"
        ).fetchall() == [(0,)]
        counts = {
            table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in COUNTED_TABLES
        }
    record = startup_status.read(paths)
    assert record is not None
    assert record["phase"] == startup_status.READY
    return counts


def test_an_inactive_reporter_writes_nothing(tmp_path: Path) -> None:
    startup_status._reset()
    paths = DataPaths.from_value(tmp_path).ensure()

    assert startup_status.current() is None

    startup_status.report(
        startup_status.MIGRATING,
        step="0092_block_content_hash",
        step_index=3,
        step_count=5,
        detail="d",
    )
    startup_status.fail("boom")
    startup_status.finish()

    assert startup_status.current() is None
    assert not paths.startup_status.exists()
    assert startup_status.read(paths) is None


def test_an_active_reporter_keeps_the_file_and_memory_in_step(reporter: DataPaths) -> None:
    paths = reporter
    record = startup_status.read(paths)
    assert record is not None
    assert record["phase"] == startup_status.PREPARING
    assert record["pid"] == os.getpid()
    assert record["process_created_at"] == psutil.Process().create_time()
    assert startup_status.current() == record

    startup_status.report(startup_status.BACKUP)
    assert startup_status.current() is not None
    assert startup_status.current()["phase"] == startup_status.BACKUP
    assert startup_status.read(paths)["phase"] == startup_status.BACKUP

    startup_status.report(
        startup_status.MIGRATING,
        step="0092_x",
        step_index=3,
        step_count=5,
        detail="d",
    )
    for source in (startup_status.current(), startup_status.read(paths)):
        assert source is not None
        assert source["phase"] == startup_status.MIGRATING
        assert (source["step"], source["step_index"], source["step_count"], source["detail"]) == (
            "0092_x",
            3,
            5,
            "d",
        )

    # The next step keeps the count but not the last step's progress line,
    # until it reports one of its own.
    startup_status.report(startup_status.MIGRATING, step="0093_y", step_index=4)
    moved = startup_status.read(paths)
    assert moved is not None
    assert (moved["step"], moved["step_index"], moved["step_count"], moved["detail"]) == (
        "0093_y",
        4,
        5,
        None,
    )
    startup_status.report(startup_status.MIGRATING, detail="e")
    assert startup_status.read(paths)["step"] == "0093_y"
    assert startup_status.read(paths)["detail"] == "e"

    startup_status.report(startup_status.STARTING)
    for source in (startup_status.current(), startup_status.read(paths)):
        assert source is not None
        assert source["phase"] == startup_status.STARTING
        assert (source["step"], source["step_index"], source["step_count"], source["detail"]) == (
            None,
            None,
            None,
            None,
        )

    startup_status.fail("boom")
    assert startup_status.current() is not None
    assert startup_status.current()["phase"] == startup_status.FAILED
    assert startup_status.current()["error"] == "boom"
    assert startup_status.read(paths)["error"] == "boom"

    startup_status.finish()
    assert startup_status.current() is None
    assert startup_status.read(paths)["phase"] == startup_status.READY

    # A failure keeps the step it reached, which says where it stopped.
    startup_status.activate(paths)
    startup_status.report(
        startup_status.MIGRATING, step="0093_x", step_index=4, step_count=5, detail="copying"
    )
    startup_status.fail("disk full")
    failed = startup_status.read(paths)
    assert failed is not None
    assert failed["phase"] == startup_status.FAILED
    assert (failed["step"], failed["step_index"], failed["step_count"]) == ("0093_x", 4, 5)


def test_a_record_only_names_a_live_server_of_its_own(tmp_path: Path) -> None:
    startup_status._reset()
    paths = DataPaths.from_value(tmp_path).ensure()

    assert startup_status.server_preparing(paths) is None

    paths.startup_status.write_text("not a record", encoding="utf-8")
    assert startup_status.server_preparing(paths) is None

    paths.startup_status.write_text(json.dumps({"schema": 2, "pid": os.getpid()}), encoding="utf-8")
    assert startup_status.server_preparing(paths) is None

    write_record(paths, phase=startup_status.READY)
    assert startup_status.server_preparing(paths) is None

    write_record(paths, phase=startup_status.MIGRATING, step="0092_block_content_hash")
    preparing = startup_status.server_preparing(paths)
    assert preparing is not None
    assert preparing["phase"] == startup_status.MIGRATING
    assert preparing["step"] == "0092_block_content_hash"

    write_record(
        paths,
        phase=startup_status.MIGRATING,
        process_created_at=psutil.Process().create_time() + 5,
    )
    assert startup_status.server_preparing(paths) is None

    child = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        dead_created_at = psutil.Process(child.pid).create_time()
    finally:
        child.kill()
        child.wait(timeout=60)
    # Windows keeps an ended process in its list for a moment.
    gone_by = time.monotonic() + 30
    while psutil.pid_exists(child.pid) and time.monotonic() < gone_by:
        time.sleep(0.05)
    assert not psutil.pid_exists(child.pid)
    write_record(paths, pid=child.pid, process_created_at=dead_created_at)
    assert startup_status.server_preparing(paths) is None


def test_an_upgrade_reports_its_steps_and_its_log(tmp_path: Path, monkeypatch, capsys) -> None:
    startup_status._reset()
    paths = DataPaths.from_value(tmp_path).ensure()
    database_path = restore_0089(paths)
    startup_status.activate(paths)

    writes: list[dict[str, Any]] = []
    writing = startup_status._write

    def recording_write() -> None:
        # The file, not current(): the lock is held while a record is written.
        writing()
        writes.append(startup_status.read(paths) or {})

    monkeypatch.setattr(startup_status, "_write", recording_write)
    before = logger_state()
    try:
        upgrade_database(database_path)
    finally:
        startup_status.finish()
        startup_status._reset()
    errors = capsys.readouterr().err

    # Every write before the final "ready" is part of the upgrade itself.
    assert [write["phase"] for write in writes] == [startup_status.MIGRATING] * (
        len(writes) - 1
    ) + [startup_status.READY]
    assert {write["step_count"] for write in writes[:-1]} == {STEPS_BETWEEN_0089_AND_HEAD}
    steps = [write["step"] for write in writes if write["step"]]
    reached: list[str] = []
    indexes: list[int] = []
    for write in writes:
        if write["step"] and (not reached or reached[-1] != write["step"]):
            reached.append(write["step"])
            indexes.append(write["step_index"])
    assert reached == [
        "0090_revision_block_lists",
        "0091_block_parents",
        "0092_block_content_hash",
        "0093_performance_plan_entries",
        "0094_generation_run_takes",
        "0095_revision_attribution",
        "0096_link_submission_note",
        "0097_translation_branch_holds",
        "0098_artifact_list_indexes",
        "0099_speech_plan_status_indexes",
        "0100_job_quick",
        "0101_deletion_indexes",
        "0102_packed_values",
        "0103_artifact_sizes",
        "0104_shared_cues",
        "0105_review_link_material",
    ]
    assert indexes == list(range(1, STEPS_BETWEEN_0089_AND_HEAD + 1))
    assert steps
    assert any(write["detail"] == "Moved the entries of 5 performance plans." for write in writes)
    # The reference check after the last step reads the whole database and
    # says so, instead of leaving the last step standing for minutes.
    assert any(
        write["step"] == "0105_review_link_material"
        and write["detail"] == "Checking every reference in the upgraded database."
        for write in writes
    )

    assert "Running upgrade 0089_job_progress_state -> 0090_revision_block_lists" in errors
    assert "Running upgrade 0093_performance_plan_entries -> 0094_generation_run_takes" in errors
    assert "Running upgrade 0094_generation_run_takes -> 0095_revision_attribution" in errors
    assert "Running upgrade 0095_revision_attribution -> 0096_link_submission_note" in errors
    assert "Running upgrade 0096_link_submission_note -> 0097_translation_branch_holds" in errors
    assert "Running upgrade 0097_translation_branch_holds -> 0098_artifact_list_indexes" in errors
    assert "Running upgrade 0098_artifact_list_indexes -> 0099_speech_plan_status_indexes" in errors
    assert "Running upgrade 0099_speech_plan_status_indexes -> 0100_job_quick" in errors
    assert "Migrating 98 plan blocks." in errors
    assert "Filling the revision block lists." in errors
    assert "Rebuilding the block indexes." in errors
    assert "Checking every reference in the upgraded database." in errors
    assert "Checked every reference in " in errors

    after = logger_state()
    for name, state in before.items():
        assert after[name] == state, name
    for name, state in after.items():
        if name not in before:
            assert state == (logging.NOTSET, 0), name
    assert bridge_handlers() == []


@pytest.mark.parametrize("step", KILLED_STEPS)
def test_a_migration_killed_at_a_step_finishes_on_the_next_start(tmp_path: Path, step: str) -> None:
    startup_status._reset()
    baseline = data_folder_with_0089(tmp_path, "baseline")
    completed = run_migrate(baseline)
    assert completed.returncode == 0, completed.stderr
    expected = database_checks(baseline)

    paths = data_folder_with_0089(tmp_path, f"killed-{step}")
    landed = kill_at_step(paths, step)
    print(f"kill at {step} landed in step {landed}")

    finished = run_migrate(paths)
    assert finished.returncode == 0, finished.stderr
    assert database_checks(paths) == expected
