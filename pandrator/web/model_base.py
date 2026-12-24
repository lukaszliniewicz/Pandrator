"""Shared SQLAlchemy declarative base and model value factories."""

from __future__ import annotations

import secrets
import threading
import time
import uuid
from datetime import UTC, datetime

from sqlalchemy.orm import DeclarativeBase


def utcnow() -> datetime:
    return datetime.now(UTC)


def as_utc(value: datetime) -> datetime:
    """SQLite returns our UTC timestamp columns without their timezone."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def new_id() -> str:
    return str(uuid.uuid4())


_ordered_id_lock = threading.Lock()
_last_ordered_moment = 0


def new_ordered_id() -> str:
    """An ID that sorts after every earlier one of this process (UUID version 7).

    For tables written thousands of rows at a time. Random IDs scatter those rows
    over the whole of every index, and on a large library each one can cost a read
    from the disk while the database is locked; these land next to each other.

    Only for rows whose ID nobody sees or shortens: IDs made within a minute share
    their first eight characters.
    """
    global _last_ordered_moment
    milliseconds, nanoseconds = divmod(time.time_ns(), 1_000_000)
    # 48 bits of milliseconds and 12 bits of their fraction, moved on by one where
    # the clock did not, or went back.
    moment = (milliseconds << 12) | (nanoseconds * 4096 // 1_000_000)
    with _ordered_id_lock:
        moment = _last_ordered_moment = max(moment, _last_ordered_moment + 1)
    value = (
        (moment >> 12) << 80
        | 0x7 << 76
        | (moment & 0xFFF) << 64
        | 0b10 << 62
        | secrets.randbits(62)
    )
    digits = f"{value:032x}"
    return f"{digits[:8]}-{digits[8:12]}-{digits[12:16]}-{digits[16:20]}-{digits[20:]}"


class Base(DeclarativeBase):
    pass
