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
    # The split a speaker apply is followed by is timed on its own as well.
    assert set(payload["runs"]) == {*module.SCENARIO_FACTORIES, "split_after_apply"}
    # The start scenarios keep nearly every block's audio, so they need a book
    # of ten times the blocks they set back to ready and skip on this small one.
    needs_a_rendered_book = {
        "start_missing": "fewer than 50 rendered blocks",
        "start_stale": "fewer than 50 rendered blocks",
        "start_missing_n50": "fewer than 500 rendered blocks",
    }
    for name, records in payload["runs"].items():
        assert records, name
        for record in records:
            assert "error" not in record, (name, record)
            if name in needs_a_rendered_book:
                assert record.get("skipped") == needs_a_rendered_book[name], (name, record)
            else:
                assert "skipped" not in record, (name, record)
    runs = payload["runs"]
    assert len(runs["split_after_apply"]) == 1
    # Reading the inspector's state writes nothing.
    for name in ("signature", "speaker_context", "speaker_preview"):
        record = runs[name][0]
        assert record["writes"] == 0, (name, record)
        assert record["statements"] > 0, (name, record)
    # An apply writes a new speaker plan. On a book this small the plan row, its
    # list row and the one entry it writes can fit in pages the database has
    # already allocated, so the apply's growth is not asserted here.
    applied = runs["speaker_apply"][0]
    assert applied["writes"] >= 1, applied
    # The split right after the apply is a real edit too.
    after = runs["split_after_apply"][0]
    assert after["writes"] >= 1, after
