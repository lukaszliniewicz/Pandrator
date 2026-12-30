"""Run-time trust for host executables and file paths in settings.

A run uses a host field (``connection_fields.HOST_FIELD_KEYS``) only from a
layer the instance administrator controls: the original workspace's own
stored settings, while that workspace's credential namespace allows host
credentials. The decision follows the layer, never the actor who starts the
run. Any other workspace runs with the installed defaults and auto-discovery;
a value stored there is refused for everyone. Inline values are refused for
everyone but the host CLI, which acts for the instance itself.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sqlalchemy.orm import Session

from ..accounts.execution_actor import HostActor, current_execution_actor
from ..ownership.credential_identity import credential_namespace
from .connection_fields import HostFieldRefused, reach_fields


def host_workspace_trusted(session: Session, workspace_id: str | None) -> bool:
    """The existing host-credential predicate: the active administrator's original workspace."""
    return credential_namespace(session, workspace_id).host_credentials_allowed


def _host_cli() -> bool:
    """The host CLI, or a job it queued; a worker with no actor is still checked."""
    return type(current_execution_actor.get()) is HostActor


def require_inline_host_fields_match(inline: Any, baseline: Any, *, where: str) -> None:
    """Refuse inline host fields that differ from what trusted layers already resolve."""
    if _host_cli():
        return
    fields = reach_fields(inline, baseline).host
    if fields:
        raise HostFieldRefused(fields, where=where)


def require_trusted_host_fields(
    session: Session,
    workspace_id: str | None,
    *,
    resolved: Mapping[str, Any],
    inline: Mapping[str, Any],
    stored: Mapping[str, Any],
    where: str,
) -> None:
    """Refuse a run whose resolved sections use an untrusted host field.

    ``resolved`` holds each section as the run will use it, ``stored`` the
    same sections from stored layers only, and ``inline`` the run's own
    override. In a trusted workspace only inline values that differ from the
    stored resolution are refused; elsewhere every set host field is.
    """
    if not any(reach_fields(value).host for value in resolved.values()):
        return
    # The host CLI may pass its own values inline; it still never runs one
    # stored in a workspace the administrator does not control.
    host_cli = _host_cli()
    if host_workspace_trusted(session, workspace_id):
        if host_cli:
            return
        fields = [
            f"{section}.{path}"
            for section, value in inline.items()
            for path in reach_fields(value, stored.get(section, {})).host
        ]
    else:
        fields = [
            f"{section}.{path}"
            for section, value in (stored if host_cli else resolved).items()
            for path in reach_fields(value).host
        ]
    if fields:
        raise HostFieldRefused(tuple(fields), where=where)


__all__ = [
    "host_workspace_trusted",
    "require_inline_host_fields_match",
    "require_trusted_host_fields",
]
