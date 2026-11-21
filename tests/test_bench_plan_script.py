"""The plan benchmark script builds a small book and reports every scenario."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "bench_plan.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("bench_plan_script", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Dataclasses resolve the module's string annotations through sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_bench_plan_reports_every_scenario(tmp_path):
    module = _load_script()
    destination = tmp_path / "bench.json"
    assert (
        module.main(
            [
                "--blocks",
                "12",
                "--speakers",
                "3",
                "--takes",
                "1",
                "--edits",
                "1",
                "--repeat",
                "1",
                "--json",
                str(destination),
            ]
        )
        == 0
    )
    payload = json.loads(destination.read_text(encoding="utf-8"))
    assert set(payload["runs"]) == set(module.SCENARIO_FACTORIES)
    for name, records in payload["runs"].items():
        assert records, name
        for record in records:
            assert "error" not in record, (name, record)
            assert "skipped" not in record, (name, record)
