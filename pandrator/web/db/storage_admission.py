"""Durable estimated-byte admission; this does not preallocate OS storage."""

from __future__ import annotations

import os
import shutil
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import and_, case, delete, func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from ..jobs.job_lease_fence import OWNED_JOB_STATUSES, job_lease_owned_filter
from .database import Database, is_sqlite_busy
from .models import Job, StorageReservation

_MIN_HEADROOM_BYTES = 16 * 1024 * 1024
# How long one try waits for the lock before it looks at the job and the disk again.
_LOCK_TRY_MS = 10_000
# Free space measured longer ago than this is measured again before it is trusted.
_MEASUREMENT_MAX_AGE_SECONDS = 1.0


@dataclass(frozen=True)
class StorageJobLease:
    job_id: str
    owner_id: str
    generation: int


@dataclass(frozen=True)
class StorageRequirement:
    path: Path
    estimated_bytes: int
    label: str = "output"


class StoragePressure(Exception):
    code = "storage_pressure"

    def __init__(
        self,
        *,
        label: str,
        estimated_bytes: int,
        free_bytes: int,
        reserved_bytes: int,
        headroom_bytes: int,
    ) -> None:
        self.label = label
        self.estimated_bytes = estimated_bytes
        self.free_bytes = free_bytes
        self.reserved_bytes = reserved_bytes
        self.headroom_bytes = headroom_bytes
        super().__init__(self.code)


class StorageLeaseLost(Exception):
    """The supplied job lease no longer authorizes a reservation."""


@dataclass(frozen=True)
class _DeviceRequirement:
    ancestor: Path
    filesystem_key: str
    estimated_bytes: int
    label: str


def _group_requirements(requirements: Sequence[StorageRequirement]) -> list[_DeviceRequirement]:
    # Validate the complete input before touching the filesystem or database.
    for requirement in requirements:
        if isinstance(requirement.estimated_bytes, bool) or not isinstance(
            requirement.estimated_bytes, int
        ):
            raise TypeError("estimated_bytes must be an integer")
        if requirement.estimated_bytes < 0:
            raise ValueError("estimated_bytes must be nonnegative")
    groups: dict[str, _DeviceRequirement] = {}
    for requirement in requirements:
        if requirement.estimated_bytes == 0:
            continue
        ancestor = requirement.path
        while True:
            try:
                device = os.stat(ancestor).st_dev
                break
            except (FileNotFoundError, NotADirectoryError):
                parent = ancestor.parent
                if parent == ancestor:
                    raise
                ancestor = parent
        key = f"dev:{device:x}"
        previous = groups.get(key)
        groups[key] = _DeviceRequirement(
            ancestor=previous.ancestor if previous else ancestor,
            filesystem_key=key,
            estimated_bytes=requirement.estimated_bytes
            + (previous.estimated_bytes if previous else 0),
            label=previous.label if previous else requirement.label,
        )
    return list(groups.values())


def _fact(group: _DeviceRequirement, free: int, reserved: int) -> dict[str, int | str]:
    headroom = max(_MIN_HEADROOM_BYTES, (group.estimated_bytes + 19) // 20)
    if free < group.estimated_bytes + reserved + headroom:
        raise StoragePressure(
            label=group.label,
            estimated_bytes=group.estimated_bytes,
            free_bytes=free,
            reserved_bytes=reserved,
            headroom_bytes=headroom,
        )
    return {
        "filesystem_key": group.filesystem_key,
        "label": group.label,
        "estimated_bytes": group.estimated_bytes,
        "free_bytes": free,
        "reserved_bytes": reserved,
        "headroom_bytes": headroom,
    }


def _measure(groups: Sequence[_DeviceRequirement]) -> list[tuple[_DeviceRequirement, int]]:
    return [(group, shutil.disk_usage(group.ancestor).free) for group in groups]


def _require_lease(unit: Session, lease: StorageJobLease) -> None:
    """Check the exact claim, never the clock: sleep must not revoke a live reservation."""

    if (
        unit.scalar(
            select(Job.id).where(
                Job.id == lease.job_id,
                job_lease_owned_filter(lease.owner_id, lease.generation),
            )
        )
        is None
    ):
        raise StorageLeaseLost()


class StorageAdmission:
    def __init__(self, database: Database) -> None:
        self._database = database

    def reserve(
        self,
        lease: StorageJobLease | None,
        requirements: Sequence[StorageRequirement],
        *,
        preserve_existing: bool = False,
    ) -> list[dict[str, int | str]]:
        if not isinstance(preserve_existing, bool):
            raise TypeError("preserve_existing must be a boolean")
        groups = _group_requirements(requirements)
        if not groups:
            return []
        # All stat/disk probes precede the writer, including retries of its SQL unit.
        if lease is None:
            return [_fact(group, free, 0) for group, free in _measure(groups)]
        deadline = time.monotonic() + self._database.write_wait_ms / 1000
        while True:
            # A busy database can hold this up for minutes, while other jobs fill
            # the disk, so each round measures again.
            measured = _measure(groups)
            measured_at = time.monotonic()
            remaining_ms = max(0, int((deadline - measured_at) * 1000))
            try:
                with self._database.immediate_session(
                    busy_timeout_ms=min(_LOCK_TRY_MS, remaining_ms)
                ) as unit:
                    age = time.monotonic() - measured_at
                    # The last round does not wait for the lock, so it always counts.
                    if age <= _MEASUREMENT_MAX_AGE_SECONDS or remaining_ms == 0:
                        return self._acquire(unit, lease, measured, preserve_existing)
                # The lock came after a wait. Let it go, measure, and take it again:
                # it is free now, and nobody waits for the disk behind it.
                continue
            except Exception as error:
                if not is_sqlite_busy(error) or time.monotonic() >= deadline:
                    raise
            with self._database.session() as reader:
                # Reading needs no lock: a cancelled job does not wait to the end.
                _require_lease(reader, lease)

    @staticmethod
    def _acquire(
        unit: Session,
        lease: StorageJobLease,
        measured: Sequence[tuple[_DeviceRequirement, int]],
        preserve_existing: bool,
    ) -> list[dict[str, int | str]]:
        now = datetime.now(UTC)  # BEGIN IMMEDIATE has already succeeded.
        _require_lease(unit, lease)
        facts = []
        for group, free in measured:
            reserved = int(
                unit.scalar(
                    select(func.coalesce(func.sum(StorageReservation.reserved_bytes), 0))
                    .join(Job, Job.id == StorageReservation.job_id)
                    .where(
                        StorageReservation.filesystem_key == group.filesystem_key,
                        StorageReservation.job_id != lease.job_id,
                        Job.status.in_(OWNED_JOB_STATUSES),
                        Job.lease_owner == StorageReservation.lease_owner,
                        Job.lease_generation == StorageReservation.lease_generation,
                        Job.lease_expires_at.is_not(None),
                    )
                )
                or 0
            )
            facts.append(_fact(group, free, reserved))
            statement = insert(StorageReservation).values(
                job_id=lease.job_id,
                filesystem_key=group.filesystem_key,
                lease_owner=lease.owner_id,
                lease_generation=lease.generation,
                reserved_bytes=group.estimated_bytes,
                created_at=now,
                updated_at=now,
            )
            unit.execute(
                statement.on_conflict_do_update(
                    index_elements=["job_id", "filesystem_key"],
                    set_={
                        "lease_owner": lease.owner_id,
                        "lease_generation": lease.generation,
                        # Nested output work must not release its parent's envelope.
                        # Admission still checks only the newly requested work above:
                        # some of the parent estimate may already be materialized.
                        "reserved_bytes": case(
                            (
                                and_(
                                    StorageReservation.lease_owner == lease.owner_id,
                                    StorageReservation.lease_generation == lease.generation,
                                ),
                                func.max(
                                    StorageReservation.reserved_bytes,
                                    group.estimated_bytes,
                                ),
                            ),
                            else_=group.estimated_bytes,
                        )
                        if preserve_existing
                        else group.estimated_bytes,
                        "updated_at": now,
                    },
                )
            )
        return facts

    def release(self, lease: StorageJobLease) -> None:
        def remove(unit: Session) -> None:
            unit.execute(
                delete(StorageReservation).where(
                    StorageReservation.job_id == lease.job_id,
                    StorageReservation.lease_owner == lease.owner_id,
                    StorageReservation.lease_generation == lease.generation,
                )
            )

        self._database.run_immediate(remove)
