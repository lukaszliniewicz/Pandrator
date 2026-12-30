"""The test parts: complete, even, and without a list to keep."""

from __future__ import annotations

import json
import re
import subprocess
from types import SimpleNamespace

import pytest

from scripts import test_shards

FILES = test_shards.discover_test_files()
TIMES = json.loads(test_shards.DURATIONS.read_text(encoding="utf-8"))
WORKFLOW = (test_shards.REPO_ROOT / ".github/workflows/tests.yml").read_text(encoding="utf-8")


def parts(count, files=FILES, seconds=TIMES["linux"]):
    return [test_shards.shard_files(index, count, files, seconds) for index in range(1, count + 1)]


@pytest.mark.parametrize(("system", "count"), [("windows", 10), ("linux", 8)])
def test_every_file_runs_exactly_once_and_the_parts_are_even(system, count):
    shards = parts(count, seconds=TIMES[system])
    assert sorted(path for shard in shards for path in shard) == FILES
    totals = [sum(TIMES[system].get(path, 1) for path in shard) for shard in shards]
    assert max(totals) < 1.1 * min(totals)


def test_a_new_file_needs_no_entry():
    new = "tests/test_written_today.py"
    assert sum(new in shard for shard in parts(8, files=[*FILES, new])) == 1


def test_a_part_that_does_not_exist_is_refused():
    for index in (0, 9):
        with pytest.raises(test_shards.TestShardError):
            test_shards.shard_files(index, 8, FILES, {})
    with pytest.raises(SystemExit):
        test_shards.main(["run", "9", "8"])


def test_a_part_without_files_does_not_run_all_of_them(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_options: pytest.fail("pytest started"))
    parts_asked_for = str(len(FILES) + 1)
    with pytest.raises(SystemExit):
        test_shards.main(["run", parts_asked_for, parts_asked_for])


def test_the_workflow_runs_every_part_of_each_system():
    for system, count in (("windows-latest", 10), ("ubuntu-latest", 8)):
        listed = re.findall(rf"\{{os: {system}, shard: (\d+), count: (\d+)\}}", WORKFLOW)
        assert listed == [(str(index), str(count)) for index in range(1, count + 1)]


def test_a_failing_run_fails_the_command(monkeypatch, tmp_path):
    commands = []

    def failing(command, check):
        commands.append(command)
        return SimpleNamespace(returncode=3)

    monkeypatch.setattr(subprocess, "run", failing)
    report = tmp_path / "results" / "part.xml"
    assert test_shards.main(["run", "1", "8", "--junitxml", str(report)]) == 3
    assert report.parent.is_dir()
    assert "--dist=loadfile" in commands[0] and commands[0][-1] in FILES
    assert "--no-loadscope-reorder" in commands[0]


def test_times_are_added_up_per_file_and_system(tmp_path):
    for system, seconds in (("Windows-1", 3.2), ("Linux-1", 0.4)):
        (tmp_path / f"{system}.xml").write_text(
            f'<testsuites><testsuite><testcase classname="tests.test_a.TestA" time="{seconds}"/>'
            '<testcase classname="tests.test_a" time="1.1"/></testsuite></testsuites>',
            encoding="utf-8",
        )
    assert test_shards.record(tmp_path) == {"windows": {"tests/test_a.py": 4}, "linux": {}}
    assert test_shards.short_files(
        ["tests/test_a.py", "tests/test_b.py"], {"tests/test_a.py": 4}
    ) == ["tests/test_b.py"]
