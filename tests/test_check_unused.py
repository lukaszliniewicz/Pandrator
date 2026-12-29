from pathlib import Path

from scripts.check_unused import unused

SOURCE = """
class Kept:
    def used(self):
        return "run_by_name"

    def run_by_name(self):
        return 1

    def _execute_known_task(self):
        return {"kind": "known_task"}

    def _execute_task_nobody_plans(self):
        return 2

    def forgotten(self):
        return 3

@app.get("/things")
def things():
    return Kept().used()
"""


def test_only_what_nobody_calls_is_reported(tmp_path: Path):
    (tmp_path / "pandrator").mkdir()
    (tmp_path / "pandrator" / "service.py").write_text(SOURCE, encoding="utf-8")
    # What an earlier build left behind neither calls anything nor has to be valid.
    (tmp_path / "pandrator" / "build").mkdir()
    (tmp_path / "pandrator" / "build" / "old.py").write_text("x = 'forgotten' (", encoding="utf-8")
    names = [line.split("'")[1] for line in unused(tmp_path, {})]
    assert names == ["_execute_task_nobody_plans", "forgotten"]


def test_an_exception_that_is_no_longer_needed_is_reported(tmp_path: Path):
    (tmp_path / "pandrator").mkdir()
    (tmp_path / "pandrator" / "service.py").write_text(SOURCE, encoding="utf-8")
    kept = {"pandrator/service.py:forgotten": "x", "pandrator/service.py:gone": "x"}
    found = unused(tmp_path, kept)
    assert not any("forgotten" in line for line in found)
    assert any(line.startswith("pandrator/service.py:gone") for line in found)
