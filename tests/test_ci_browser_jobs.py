"""Which browser jobs the "Tests" workflow starts."""

import json
import re

import pytest

from scripts.ci_browser_jobs import ALL_SPECS, SERVER_SPECS, browser_jobs
from scripts.test_shards import REPO_ROOT

SCRIPTS = json.loads((REPO_ROOT / "web/package.json").read_text(encoding="utf-8"))["scripts"]


def test_a_pull_request_runs_all_specs_on_linux_and_the_server_specs_on_windows():
    jobs = browser_jobs({"EVENT": "pull_request"})
    linux = [job for job in jobs if job["os"] == "ubuntu-latest"]
    assert {(job["browser"], job["shard"], job["count"]) for job in linux} == {
        ("chromium", 1, 2),
        ("chromium", 2, 2),
        ("firefox", 1, 2),
        ("firefox", 2, 2),
    }
    assert {job["script"] for job in linux} == {ALL_SPECS}
    windows = [job for job in jobs if job not in linux]
    assert [(job["browser"], job["script"]) for job in windows] == [("chromium", SERVER_SPECS)]
    assert browser_jobs({"EVENT": "push"}) == jobs


@pytest.mark.parametrize(
    ("chosen", "count"),
    [
        ({}, 12),
        ({"E2E_OS": "all", "E2E_BROWSER": "all", "E2E_SHARD": "all"}, 12),
        ({"E2E_OS": "windows-latest", "E2E_BROWSER": "firefox"}, 4),
        ({"E2E_OS": "ubuntu-latest", "E2E_BROWSER": "firefox", "E2E_SHARD": "2"}, 1),
    ],
)
def test_a_run_by_hand_has_every_combination_or_the_chosen_ones(chosen, count):
    jobs = browser_jobs({"EVENT": "workflow_dispatch", **chosen})
    assert len(jobs) == count
    assert {job["script"] for job in jobs} == {ALL_SPECS}


def test_the_scripts_exist_and_name_only_specs_that_exist():
    assert SCRIPTS[ALL_SPECS] == "playwright test"
    specs = re.findall(r"tests/\S+", SCRIPTS[SERVER_SPECS])
    assert len(specs) > 10
    assert [spec for spec in specs if not (REPO_ROOT / "web" / spec).is_file()] == []
