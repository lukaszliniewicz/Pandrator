"""Print the browser jobs of a run of the "Tests" workflow, for its matrix."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping

PARTS = {"ubuntu-latest": 3, "windows-latest": 4}
BROWSERS = ("chromium", "firefox")
ALL_SPECS = "test:e2e"
# The specs that work with the real server and with files (web/package.json).
SERVER_SPECS = "test:e2e:server"


def browser_jobs(environment: Mapping[str, str]) -> list[dict[str, str | int]]:
    """All combinations when started by hand; Windows in short for the rest."""
    jobs: list[dict[str, str | int]] = [
        {"os": system, "browser": browser, "shard": shard, "count": count, "script": ALL_SPECS}
        for system, count in PARTS.items()
        for browser in BROWSERS
        for shard in range(1, count + 1)
    ]
    if environment.get("EVENT") != "workflow_dispatch":
        return [job for job in jobs if job["os"] == "ubuntu-latest"] + [
            {
                "os": "windows-latest",
                "browser": "chromium",
                "shard": 1,
                "count": 1,
                "script": SERVER_SPECS,
            }
        ]
    wanted = {name: environment.get(f"E2E_{name.upper()}") for name in ("os", "browser", "shard")}
    return [
        job
        for job in jobs
        if all(value in (None, "", "all", str(job[name])) for name, value in wanted.items())
    ]


if __name__ == "__main__":
    print("jobs=" + json.dumps(browser_jobs(os.environ)))
