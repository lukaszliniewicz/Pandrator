"""Bounded chunking and loading rows of one model by ID."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

DEFAULT_BATCH_SIZE = 500


def in_batches(values: Iterable[Any], size: int = DEFAULT_BATCH_SIZE) -> Iterator[list[Any]]:
    """Yield consecutive slices of at most ``size`` items."""
    batch: list[Any] = []
    for value in values:
        batch.append(value)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


def rows_by_id(
    session: Session,
    model: Any,
    ids: Iterable[str],
    *,
    size: int = DEFAULT_BATCH_SIZE,
    populate_existing: bool = False,
) -> dict[str, Any]:
    """Load distinct rows of ``model`` by their string ``id`` in bounded queries."""
    wanted = list(dict.fromkeys(ids))
    result: dict[str, Any] = {}
    for group in in_batches(wanted, size):
        statement = select(model).where(model.id.in_(group))
        if populate_existing:
            statement = statement.execution_options(populate_existing=True)
        for row in session.scalars(statement).all():
            result[row.id] = row
    return result
