"""Transactional idempotency reservations for exact API mutations."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import delete, select
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from .auth import Principal
from .credentials import SecretRedactor
from .database import Database
from .generation_history_reads import project_generation_run
from .models import ApiIdempotency, utcnow
from .project_settings_policy import public_project_settings

_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,199}$")

# These operations store only the identity of what they made, and build their
# answer from it on every replay, so the stored value is not the answer.
_RECEIPT_ONLY_OPERATIONS = frozenset(
    {
        "previewProjectOperation",
        "executeProjectOperation",
        "cancelProjectOperation",
        "createQuickTranscription",
    }
)


class IdempotencyError(RuntimeError):
    code: str
    retryable: bool = False

    def __init__(self, message: str):
        super().__init__(message)


class IdempotencyConflict(IdempotencyError):
    code = "idempotency_conflict"


class IdempotencyInProgress(IdempotencyError):
    code = "idempotency_in_progress"
    retryable = True


@dataclass(slots=True)
class IdempotencyReservation:
    record: ApiIdempotency
    replayed: bool

    @property
    def response(self) -> tuple[dict[str, Any], int] | None:
        if not self.replayed:
            return None
        return (
            dict(self.record.response_json or {}),
            int(self.record.status_code or 200),
        )


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class IdempotencyService:
    def __init__(
        self,
        database: Database,
        redactor: SecretRedactor,
        *,
        retention_hours: int = 24,
        in_progress_minutes: int = 10,
    ) -> None:
        self.database = database
        self.redactor = redactor
        self.retention_hours = max(1, min(int(retention_hours), 168))
        self.in_progress_minutes = max(
            1,
            min(int(in_progress_minutes), 60),
        )

    @staticmethod
    def request_digest(operation_id: str, payload: Any) -> str:
        canonical = json.dumps(
            {
                "operation_id": operation_id,
                "payload": payload,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def validate_key(value: object) -> str:
        key = str(value or "").strip()
        if not _KEY.fullmatch(key):
            raise ValueError(
                "Idempotency-Key must contain 8-200 safe ASCII characters."
            )
        return key

    def _replay_existing(
        self,
        existing: ApiIdempotency | None,
        *,
        operation_id: str,
        digest: str,
        now: datetime,
        legacy_payload: Callable[[ApiIdempotency], dict[str, Any] | None] | None,
    ) -> IdempotencyReservation | None:
        if existing is None or _aware(existing.expires_at) <= now:
            return None
        if existing.request_digest != digest:
            fallback = legacy_payload(existing) if legacy_payload is not None else None
            if fallback is None or self.request_digest(operation_id, fallback) != existing.request_digest:
                raise IdempotencyConflict(
                    "This idempotency key was already used with different arguments."
                )
        if existing.state in {"completed", "failed"}:
            return IdempotencyReservation(existing, replayed=True)
        stale_after = _aware(existing.created_at) + timedelta(minutes=self.in_progress_minutes)
        if stale_after > now:
            raise IdempotencyInProgress("The original request is still in progress.")
        if existing.resource_id:
            raise IdempotencyInProgress(
                "The original request is recovering from its recorded resource."
            )
        return None

    def replay_if_present(
        self,
        session: Session,
        *,
        principal: Principal,
        operation_id: str,
        idempotency_key: object,
        payload: Any,
        legacy_payload: Callable[[ApiIdempotency], dict[str, Any] | None] | None = None,
    ) -> IdempotencyReservation | None:
        """Inspect a retry without reserving, expiring or deleting any row.

        The caller must prove access to a recorded resource before this lookup.
        A fresh request can then stage files before its atomic final reservation.
        """
        key = self.validate_key(idempotency_key)
        existing = session.scalar(
            select(ApiIdempotency).where(
                ApiIdempotency.principal_subject == principal.subject,
                ApiIdempotency.operation_id == operation_id,
                ApiIdempotency.idempotency_key == key,
            )
        )
        return self._replay_existing(
            existing,
            operation_id=operation_id,
            digest=self.request_digest(operation_id, payload),
            now=utcnow(),
            legacy_payload=legacy_payload,
        )

    def lookup(
        self,
        session: Session,
        *,
        principal: Principal,
        idempotency_key: object,
        view: str = "full",
    ) -> dict[str, Any]:
        """Say what became of one of this principal's keyed requests.

        Read only. A key that names no request, an expired one, or more than
        one request (the same key used for two different operations) is
        "unknown": no answer can then be attributed to a particular request.
        """
        key = self.validate_key(idempotency_key)
        now = utcnow()
        records = [
            record
            for record in session.scalars(
                select(ApiIdempotency)
                .where(
                    ApiIdempotency.principal_subject == principal.subject,
                    ApiIdempotency.idempotency_key == key,
                )
                .limit(10)
            )
            if _aware(record.expires_at) > now
        ]
        answer: dict[str, Any] = {
            "state": "unknown",
            "status_code": None,
            "resource_id": None,
            "response": None,
            "age_seconds": None,
        }
        if len(records) != 1:
            return answer
        record = records[0]
        age = max(0.0, (now - _aware(record.created_at)).total_seconds())
        if record.state not in {"completed", "failed"}:
            # A stale reservation without a resource is run again on retry.
            if record.resource_id or age < self.in_progress_minutes * 60:
                answer.update(state="running", resource_id=record.resource_id, age_seconds=age)
            return answer
        response: Any = None
        if record.operation_id not in _RECEIPT_ONLY_OPERATIONS:
            # The routes apply these projections when they answer, so the
            # stored value must not show more than the original answer did.
            response = public_project_settings(record.response_json or {})
            if record.operation_id == "startGenerationRun" and view == "compact":
                response = project_generation_run(response, view=view)
        answer.update(
            state="completed",
            status_code=int(record.status_code or 200),
            resource_id=record.resource_id,
            response=response,
            age_seconds=age,
        )
        return answer

    def begin(
        self,
        session: Session,
        *,
        principal: Principal,
        operation_id: str,
        idempotency_key: object,
        payload: Any,
        legacy_payload: Callable[[ApiIdempotency], dict[str, Any] | None] | None = None,
    ) -> IdempotencyReservation:
        key = self.validate_key(idempotency_key)
        digest = self.request_digest(operation_id, payload)
        existing = session.scalar(
            select(ApiIdempotency).where(
                ApiIdempotency.principal_subject == principal.subject,
                ApiIdempotency.operation_id == operation_id,
                ApiIdempotency.idempotency_key == key,
            )
        )
        now = utcnow()
        replay = self._replay_existing(
            existing, operation_id=operation_id, digest=digest, now=now,
            legacy_payload=legacy_payload,
        )
        if replay is not None:
            return replay
        if existing is not None:
            session.delete(existing)
            session.flush()

        record = ApiIdempotency(
            principal_subject=principal.subject,
            operation_id=operation_id,
            idempotency_key=key,
            request_digest=digest,
            state="in_progress",
            expires_at=now + timedelta(hours=self.retention_hours),
        )
        session.add(record)
        session.flush()
        return IdempotencyReservation(record, replayed=False)

    def complete(
        self,
        session: Session,
        reservation: IdempotencyReservation,
        *,
        response: dict[str, Any],
        status_code: int,
        resource_kind: str | None = None,
        resource_id: str | None = None,
    ) -> None:
        safe_response = self.redactor.redact_value(response)
        if not isinstance(safe_response, dict):
            safe_response = {}
        reservation.record.state = "completed" if status_code < 400 else "failed"
        reservation.record.status_code = int(status_code)
        reservation.record.response_json = safe_response
        reservation.record.resource_kind = resource_kind
        reservation.record.resource_id = resource_id
        session.flush()

    def load_in_progress(
        self,
        session: Session,
        reservation_id: str,
        *,
        principal: Principal,
    ) -> IdempotencyReservation:
        """Reattach the exact committed reservation for a later transaction."""
        record = session.get(ApiIdempotency, reservation_id)
        if record is None or record.principal_subject != principal.subject:
            raise KeyError(reservation_id)
        if record.state != "in_progress":
            raise IdempotencyInProgress(
                "The original request is no longer available for completion."
            )
        return IdempotencyReservation(record, replayed=False)

    def abandon_in_progress(
        self,
        session: Session,
        reservation: IdempotencyReservation,
    ) -> None:
        """Remove only this fresh unfinished reservation after a local failure."""
        if reservation.replayed or reservation.record.state != "in_progress":
            return
        session.delete(reservation.record)
        session.flush()

    def cleanup(self) -> int:
        with self.database.session() as session:
            result = session.execute(
                delete(ApiIdempotency).where(ApiIdempotency.expires_at < utcnow())
            )
            return int(cast(CursorResult[Any], result).rowcount or 0)
