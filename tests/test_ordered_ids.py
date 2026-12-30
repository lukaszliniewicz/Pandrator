"""IDs for bulk rows sort in the order they were made, whatever the clock does."""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor

from pandrator.web.db import model_base
from pandrator.web.db.model_base import new_ordered_id


def test_ids_are_valid_and_sort_in_the_order_they_were_made():
    ids = [new_ordered_id() for _ in range(5000)]
    assert ids == sorted(ids)
    assert len(set(ids)) == len(ids)
    for value in ids[:50]:
        parsed = uuid.UUID(value)
        assert (str(parsed), parsed.version, parsed.variant) == (value, 7, uuid.RFC_4122)


def test_ids_made_by_many_threads_are_unique():
    with ThreadPoolExecutor(8) as pool:
        batches = list(pool.map(lambda _: [new_ordered_id() for _ in range(500)], range(16)))
    # Each thread's own rows stay in order; no two threads share one.
    assert all(batch == sorted(batch) for batch in batches)
    assert len({value for batch in batches for value in batch}) == 16 * 500


def test_a_clock_that_stands_still_or_goes_back_keeps_the_order(monkeypatch):
    first = new_ordered_id()
    moments = iter([5_000_000_000] * 4)
    monkeypatch.setattr(model_base.time, "time_ns", lambda: next(moments))
    later = [new_ordered_id() for _ in range(4)]
    assert [first, *later] == sorted([first, *later])
