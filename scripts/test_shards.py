"""Run Pandrator's Python tests in even parts, several files at a time."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from xml.etree import ElementTree

REPO_ROOT = Path(__file__).resolve().parents[1]
# Seconds per test file on CI's machines; ``record`` renews it from a full run.
DURATIONS = REPO_ROOT / "scripts" / "test_durations.json"
SHORT_SECONDS = 2
WORKERS = 3


class TestShardError(ValueError):
    """The requested part does not exist or has no files."""


def discover_test_files(root: Path = REPO_ROOT) -> list[str]:
    return sorted(path.relative_to(root).as_posix() for path in (root / "tests").glob("test_*.py"))


def recorded_seconds() -> dict[str, float]:
    system = "windows" if sys.platform == "win32" else "linux"
    return json.loads(DURATIONS.read_text(encoding="utf-8"))[system]


def shard_files(
    index: int, count: int, files: Iterable[str], seconds: Mapping[str, float]
) -> list[str]:
    """Return the files of part ``index`` of ``count``; each file is in exactly one.

    The longest files are dealt out first, each to the part with the least to
    do, so the parts take about as long as each other. A new test file needs no
    entry anywhere: without a recorded time it counts as a short one.
    """
    if not 1 <= index <= count:
        raise TestShardError(f"There is no part {index} of {count}.")

    def cost(path: str) -> float:
        return seconds.get(path, SHORT_SECONDS / 2)

    totals = [0.0] * count
    shards: list[list[str]] = [[] for _ in range(count)]
    for path in sorted(set(files), key=lambda path: (-cost(path), path)):
        least = totals.index(min(totals))
        totals[least] += cost(path)
        shards[least].append(path)
    return shards[index - 1]


def short_files(files: Iterable[str], seconds: Mapping[str, float]) -> list[str]:
    """Return the files that take less than two seconds each, for a quick local run."""
    return [path for path in files if path not in seconds]


def pytest_command(files: Sequence[str], junitxml: Path | None = None) -> list[str]:
    # Tests of one file share fixtures, so a file stays with one worker. The files come
    # longest first; pytest-xdist would sort them by their number of tests, and a long
    # file with few tests would keep one worker busy after the others have finished.
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "-n",
        str(WORKERS),
        "--dist=loadfile",
        "--no-loadscope-reorder",
    ]
    if junitxml is not None:
        command.extend(("--junitxml", str(junitxml)))
    return [*command, *files]


def run(files: Sequence[str], junitxml: Path | None = None) -> int:
    if not files:
        # Without a file pytest would run all of them.
        raise TestShardError("There are no test files in this selection.")
    if junitxml is not None:
        junitxml.parent.mkdir(parents=True, exist_ok=True)
    return subprocess.run(pytest_command(files, junitxml), check=False).returncode


def record(results: Path) -> dict[str, dict[str, int]]:
    """Add up the times in a full run's JUnit files, named after their system."""
    seconds: dict[str, defaultdict[str, float]] = {
        "linux": defaultdict(float),
        "windows": defaultdict(float),
    }
    for report in sorted(results.rglob("*.xml")):
        system = "windows" if report.stem.lower().startswith("windows") else "linux"
        for case in ElementTree.parse(report).getroot().iter("testcase"):
            path = "/".join(str(case.get("classname")).split(".")[:2]) + ".py"
            seconds[system][path] += float(case.get("time") or 0)
    return {
        system: {
            path: round(total) for path, total in sorted(times.items()) if total >= SHORT_SECONDS
        }
        for system, times in seconds.items()
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run_parser = commands.add_parser("run", help="Run part INDEX of COUNT.")
    run_parser.add_argument("index", type=int)
    run_parser.add_argument("count", type=int)
    run_parser.add_argument("--junitxml", type=Path, metavar="PATH")
    commands.add_parser("fast", help="Run the files that take less than two seconds each.")
    record_parser = commands.add_parser(
        "record", help="Renew the recorded times from the JUnit files of a full run."
    )
    record_parser.add_argument("results", type=Path)
    arguments = parser.parse_args(argv)

    if arguments.command == "record":
        times = record(arguments.results)
        DURATIONS.write_text(json.dumps(times, indent=1) + "\n", encoding="utf-8")
        return 0
    files, seconds = discover_test_files(), recorded_seconds()
    try:
        if arguments.command == "fast":
            return run(short_files(files, seconds))
        part = shard_files(arguments.index, arguments.count, files, seconds)
        return run(part, arguments.junitxml)
    except TestShardError as error:
        parser.error(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
