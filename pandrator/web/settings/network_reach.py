"""The addresses a workspace may use, from its owner and the administrator's list."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy.orm import Session

from pandrator.logic.network_reach import (
    NetworkReach,
    network_reach_scope,
    normalize_allowed_address,
)

from ..db.database import Database
from ..db.models import AppSetting
from ..ownership.credential_identity import credential_namespace

# A plain list of ``host:port``, kept for the whole installation.
ALLOWED_ADDRESSES_SETTING = "network.allowed_addresses"
_MOST_ALLOWED_ADDRESSES = 100


def prepare_allowed_addresses(value: Any) -> list[str]:
    if not isinstance(value, list) or len(value) > _MOST_ALLOWED_ADDRESSES:
        raise ValueError(
            f"Give the allowed addresses as a list of at most {_MOST_ALLOWED_ADDRESSES}."
        )
    return list(dict.fromkeys(normalize_allowed_address(item) for item in value))


def workspace_reach(session: Session, workspace_id: str | None) -> NetworkReach | None:
    """None where the workspace may use the credentials of the host: it may call anything."""
    if credential_namespace(session, workspace_id).host_credentials_allowed:
        return None
    record = session.get(AppSetting, ALLOWED_ADDRESSES_SETTING)
    stored = record.value_json if record is not None else []
    return NetworkReach(
        frozenset(str(item) for item in stored if item) if isinstance(stored, list) else frozenset()
    )


@contextmanager
def workspace_reach_scope(database: Database, workspace_id: str | None) -> Iterator[None]:
    """Hold every call made inside to the addresses this workspace may use."""
    with database.snapshot_session() as session:
        try:
            reach = workspace_reach(session, workspace_id)
        except (LookupError, RuntimeError, ValueError):
            # An archived workspace still has work to end, such as its deletion.
            reach = NetworkReach()
    with network_reach_scope(reach):
        yield


__all__ = [
    "ALLOWED_ADDRESSES_SETTING",
    "prepare_allowed_addresses",
    "workspace_reach",
    "workspace_reach_scope",
]
