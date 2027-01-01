"""Old versions and leftovers go; what a pointer, a program or an open operation needs stays."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from pandrator_manager.components.audiocpp import ASSETS
from pandrator_manager.components.audiocpp_server_options import keep_unreadable_settings
from pandrator_manager.context import WorkspaceLayout
from pandrator_manager.environments import PIXI_VERSION
from pandrator_manager.log_files import limit_log, rotate_log
from pandrator_manager.models import OperationKind, OperationRecord, OperationState
from pandrator_manager.operations.tidy import remove, set_aside

DAY = 24 * 60 * 60


class Installation:
    def __init__(self, root: Path) -> None:
        self.layout = WorkspaceLayout.from_value(root)
        self.layout.ensure_base_directories()
        self.operations: list[OperationRecord] = []
        self.results: dict[str, dict] = {}
        self.store = SimpleNamespace(
            list_operations=lambda limit: self.operations,
            operation_tasks=lambda identifier: [self.task(self.results.get(identifier, {}))],
        )
        self.operation(OperationState.SUCCEEDED, "installed")

    @staticmethod
    def task(result: dict) -> SimpleNamespace:
        return SimpleNamespace(result=result, model_dump_json=lambda: json.dumps(result))

    def versions(self, component: str) -> Path:
        return {
            "pandrator": self.layout.app_versions,
            "manager": self.layout.manager_versions,
        }.get(component, self.layout.services / component / "versions")

    def slot(self, component: str, name: str, *, days: float = 5, made: bool = True) -> Path:
        slot = self.versions(component) / name
        slot.mkdir(parents=True)
        (slot / "program").write_bytes(b"x" * 1000)
        os.utime(slot, (time.time() - days * DAY,) * 2)
        if made:
            self.operation(OperationState.SUCCEEDED, f"made-{component}-{name}")
            self.results[f"made-{component}-{name}"] = {"active_path": str(slot)}
        return slot

    def activate(self, component: str, slot: Path, *, days: float = 3) -> None:
        pointer = self.versions(component).parent / "current.json"
        pointer.write_text(json.dumps({"path": str(slot), "version": slot.name}))
        os.utime(pointer, (time.time() - days * DAY,) * 2)

    def operation(self, state: OperationState, identifier: str) -> None:
        self.operations.append(
            OperationRecord(
                id=identifier,
                plan_id="plan",
                kind=OperationKind.UPDATE,
                state=state,
                created_at=datetime.now(UTC),
            )
        )
        for root in (self.layout.staging, self.layout.backups):
            (root / identifier).mkdir(parents=True, exist_ok=True)
            (root / identifier / "file").write_bytes(b"x")

    def tidy(self) -> None:
        remove(self.layout, set_aside(self.layout, self.store))  # type: ignore[arg-type]

    def left(self, component: str) -> set[str]:
        return {path.name for path in self.versions(component).iterdir()}


@pytest.fixture
def installation(tmp_path):
    return Installation(tmp_path)


def test_only_the_active_versions_stay(installation):
    for component, names in {
        "pandrator": ("old", "older", "active"),
        "audio_cpp": ("0.9.6", "0.9.9"),
        "manager": ("0.9.42", "0.9.43", "my-experiment"),
    }.items():
        slots = [installation.slot(component, name) for name in names]
        installation.activate(component, slots[1] if component == "manager" else slots[-1])
    # An engine's own tools, which its start script looks for there.
    installation.slot("audio_cpp", "bin", made=False)
    # Without a pointer nobody can say which one is right.
    installation.slot("kokoro", "one")
    installation.slot("kokoro", "two")

    installation.tidy()

    assert installation.left("pandrator") == {"active"}
    assert installation.left("audio_cpp") == {"0.9.9", "bin"}
    assert installation.left("manager") == {"0.9.43", "my-experiment"}
    assert installation.left("kokoro") == {"one", "two"}


def test_the_version_before_stays_for_a_day_but_a_removed_model_goes_at_once(installation):
    installation.slot("pandrator", "older", days=9)
    installation.slot("pandrator", "before", days=2)
    installation.activate("pandrator", installation.slot("pandrator", "new", days=0), days=0)
    installation.slot("audio_cpp", "with the model")
    installation.activate("audio_cpp", installation.slot("audio_cpp", "without", days=0), days=0)

    installation.tidy()

    assert installation.left("pandrator") == {"before", "new"}
    assert installation.left("audio_cpp") == {"without"}


def test_a_version_that_a_program_runs_from_stays(installation):
    old = installation.slot("pandrator", "old")
    installation.activate("pandrator", installation.slot("pandrator", "active"))
    program = subprocess.Popen(
        [sys.executable, "-c", "print(1, flush=True); input()"],
        cwd=old,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        assert program.stdout is not None
        program.stdout.readline()
        installation.tidy()
        assert installation.left("pandrator") == {"old", "active"}
        assert (old / "program").is_file()
    finally:
        program.communicate(b"\n", timeout=30)
    installation.tidy()
    assert installation.left("pandrator") == {"active"}


def test_an_operation_that_needs_a_person_keeps_what_it_names(installation):
    installation.slot("pandrator", "before-the-failure")
    installation.slot("pandrator", "unrelated")
    installation.activate("pandrator", installation.slot("pandrator", "active"))
    installation.operation(OperationState.RECOVERY_REQUIRED, "open")
    installation.operation(OperationState.FAILED, "ended")
    installation.operation(OperationState.SUCCEEDED, "done")
    installation.results["open"] = {"previous_pointer": {"path": "/x/before-the-failure"}}
    # Not the Manager's own.
    (installation.layout.backups / "my-copy").mkdir()

    installation.tidy()

    assert installation.left("pandrator") == {"before-the-failure", "active"}
    layout = installation.layout
    assert {path.name for path in layout.staging.iterdir()} == {"open"}
    assert {path.name for path in layout.backups.iterdir()} == {"open", "my-copy"}


def test_nothing_goes_while_an_operation_runs(installation):
    installation.slot("audio_cpp", "old")
    installation.activate("audio_cpp", installation.slot("audio_cpp", "active"))
    installation.operation(OperationState.RUNNING, "running")
    installation.tidy()
    assert installation.left("audio_cpp") == {"old", "active"}


def test_downloads_of_earlier_versions_go_after_a_week(installation):
    cache = installation.layout.cache
    current = next(iter(ASSETS.values()))[0].name
    files = {
        cache / "artifacts/audio_cpp/audio-v0.1.0.zip": 8,
        cache / "artifacts/audio_cpp/audio-v0.2.0.zip": 2,
        cache / f"artifacts/audio_cpp/{current}": 90,
        cache / "artifacts/pixi-0.1.0/pixi.tar.gz": 90,
        cache / "releases/0123abcd/pandrator-manager.zip": 8,
        cache / "huggingface/hub/model": 90,
    }
    for path, days in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        os.utime(path, (time.time() - days * DAY,) * 2)
    installation.tidy()
    assert {path.name for path in files if path.exists()} == {"audio-v0.2.0.zip", current, "model"}


def test_a_log_is_emptied_while_a_program_writes_into_it(tmp_path, monkeypatch):
    monkeypatch.setattr("pandrator_manager.log_files._WHILE_RUNNING", 1000)
    log = tmp_path / "service.log"
    writer = "import sys\nfor line in sys.stdin: print(line * 100, end='', flush=True)"
    with log.open("ab", buffering=0) as handle:
        program = subprocess.Popen(
            [sys.executable, "-c", writer], stdin=subprocess.PIPE, stdout=handle, text=True
        )
        assert program.stdin is not None

        def write(line: str, expected: int) -> None:
            assert program.stdin is not None
            program.stdin.write(line + "\n")
            program.stdin.flush()
            deadline = time.monotonic() + 30
            while log.stat().st_size < expected and time.monotonic() < deadline:
                time.sleep(0.02)

        write("before", 600)
        limit_log(log, handle)
        assert not (tmp_path / "service.log.1").exists()
        write("longer than allowed", 2600)
        limit_log(log, handle)
        assert log.stat().st_size == 0
        assert (tmp_path / "service.log.1").read_text().startswith("before")
        write("after", 500)
        program.stdin.close()
        program.wait(timeout=30)
    assert log.read_text() == "after\n" * 100


def test_a_log_that_cannot_be_renamed_does_not_stop_a_start(tmp_path, monkeypatch):
    monkeypatch.setattr("pandrator_manager.log_files._AT_START", 5)
    log = tmp_path / "service.log"
    rotate_log(log)
    log.write_text("long enough")

    def refuse(*_paths):
        raise PermissionError("used by another process")

    with monkeypatch.context() as held:
        held.setattr(os, "replace", refuse)
        rotate_log(log)
    assert log.exists()
    rotate_log(log)
    assert not log.exists() and (tmp_path / "service.log.1").exists()


def test_settings_that_cannot_be_read_are_kept_beside_the_new_ones(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    (old / "server.json").write_text('{"threads": 12 "port": 1}')
    keep_unreadable_settings(old, new)
    assert (new / "server.json.unreadable").read_text() == '{"threads": 12 "port": 1}'
    (new / "server.json.unreadable").unlink()
    (old / "server.json").write_text('{"threads": 12}')
    keep_unreadable_settings(old, new)
    assert list(new.iterdir()) == []


def _programs(installation) -> dict[str, Path]:
    end = ".exe" if os.name == "nt" else ""
    programs = {
        name: installation.layout.bin / f"{name}{end}"
        for name in ("pixi", "pixi-0.85.0", f"pixi-{PIXI_VERSION}", "pixi-99.0.0")
    }
    for path in programs.values():
        path.write_bytes(b"x")
    return programs


def _starting(installation) -> None:
    remove(
        installation.layout,
        set_aside(installation.layout, installation.store, starting=True),  # type: ignore[arg-type]
    )


def _manifest(slot: Path, requires: str) -> None:
    (slot / "pixi.toml").write_text(f'[workspace]\nrequires-pixi = "{requires}"\n')


def test_old_pixi_programs_go_once_no_kept_version_asks_for_them(installation):
    programs = _programs(installation)
    before = installation.slot("pandrator", "0.21.2")
    _manifest(before, "==0.83.0")
    current = installation.slot("pandrator", "0.23.3")
    _manifest(current, ">=0.83.0")
    # The version before stays for a day after an update, and asks for the old one.
    installation.activate("pandrator", current, days=0)

    _starting(installation)
    assert all(path.is_file() for path in programs.values())

    installation.activate("pandrator", current)
    installation.tidy()  # During an update, what this Manager runs may still name it.
    assert programs["pixi"].is_file()
    _starting(installation)
    assert [name for name, path in programs.items() if path.is_file()] == [
        f"pixi-{PIXI_VERSION}",
        "pixi-99.0.0",
    ]


@pytest.mark.parametrize(
    "manifest", ["not a manifest [", '[workspace]\nrequires-pixi = "==0.83.0"\n']
)
def test_old_pixi_programs_stay_beside_anything_that_may_need_them(installation, manifest):
    programs = _programs(installation)
    # The installer before the Manager left folders like this one.
    old = installation.layout.root / "Pandrator"
    old.mkdir()
    (old / "pixi.toml").write_text(manifest)

    _starting(installation)
    assert all(path.is_file() for path in programs.values())


def test_the_old_pixi_stays_until_the_new_one_is_there(installation):
    programs = _programs(installation)
    programs[f"pixi-{PIXI_VERSION}"].unlink()
    _starting(installation)
    assert programs["pixi"].is_file()
