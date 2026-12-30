"""The journal of a speech plan's preparation, which a crash can cut off anywhere."""

from pathlib import Path

from pandrator.web.plans.finished_units import FinishedUnits

REQUESTS = ["first", "second", "third"]


def _unit(index: int) -> dict:
    return {
        "items": [{"index": index, "text": f"Zażółć {index}"}],
        "plan": {"status": "planned"},
        "cost": 0.01,
        "response_count": 1,
        "usage": {},
        "cost_sources": [],
    }


def test_a_line_cut_off_within_a_letter_costs_only_itself(tmp_path) -> None:
    FinishedUnits(tmp_path, "job", REQUESTS).add(_unit(0))
    (journal,) = tmp_path.iterdir()
    with journal.open("ab") as file:
        file.write(b'{"request": "second", "text": "Za\xc5')

    again = FinishedUnits(tmp_path, "job", REQUESTS)
    assert len(again.completed()) == 1
    again.add(_unit(1))
    again.add(_unit(2))

    kept = FinishedUnits(tmp_path, "job", REQUESTS).completed().values()
    assert [unit["items"][0]["text"] for unit in kept] == ["Zażółć 0", "Zażółć 1", "Zażółć 2"]


def test_a_write_that_breaks_off_costs_only_itself(tmp_path, monkeypatch) -> None:
    units = FinishedUnits(tmp_path, "job", REQUESTS)
    units.add(_unit(0))
    real = Path.open

    def full(path, *args, **kwargs):
        with real(path, "ab") as file:
            file.write(b'{"request": "second", "te')
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Path, "open", full)
    units.add(_unit(1))
    monkeypatch.undo()
    units.add(_unit(2))

    kept = FinishedUnits(tmp_path, "job", REQUESTS).completed().values()
    assert [unit["items"][0]["text"] for unit in kept] == ["Zażółć 0", "Zażółć 2"]
