"""Connection and host fields that inline run settings add to a session.

Inline settings may repeat what the session already resolves; only a value
that differs, types included, counts. Section-shaped values are compared with
the session's resolved section, ``stage_settings`` entries and flat keys with
the flattened sections their stage reads, as the stage resolver flattens them.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from ..access.workspace_policy import actor_manages_workspace
from ..accounts.execution_actor import current_execution_actor
from ..db.database import Database
from ..ownership.settings_identity import settings_workspace_id
from ..settings.connection_fields import ReachFields, reach_fields, require_inline_reach
from ..settings.settings_policy import SETTING_SECTIONS, adapt_runtime_settings
from ..settings.workflow_stage_types import stage_settings_from_input
from ..settings.workspace_settings import WorkspaceSettingsService
from .workflow_resolution import STAGE_SETTING_SECTIONS


def _flattened(resolved: Mapping[str, Any], sections: Iterable[str]) -> dict[str, Any]:
    flat: dict[str, Any] = {}
    for section in sections:
        flat.update(adapt_runtime_settings(section, dict(resolved.get(section) or {})))
    return flat


def _stage_settings(value: Any) -> dict[str, Any]:
    # Normalised as the stage resolver normalises them; a retired key that a
    # current key shadows is never used, so it is not compared either.
    return stage_settings_from_input(value) if isinstance(value, Mapping) else {}


def inline_reach(
    database: Database,
    session_id: str,
    value: Any,
    *,
    flat_sections: tuple[str, ...],
) -> ReachFields:
    """Fields in ``value`` that this session does not already resolve to."""
    if not isinstance(value, Mapping) or not reach_fields(value):
        return reach_fields(value)
    stages = _stage_settings(value.get("stage_settings"))
    needed = set(flat_sections)
    needed.update(key for key in value if key in SETTING_SECTIONS)
    for stage in stages:
        needed.update(STAGE_SETTING_SECTIONS.get(str(stage), ()))
    sections = [section for section in SETTING_SECTIONS if section in needed]
    resolved: dict[str, Any] = {}
    if sections:
        try:
            with database.snapshot_session() as session:
                resolved, _digest = WorkspaceSettingsService(database).resolve_in_session(
                    session, session_id, sections, _check_host_fields=False
                )
        except KeyError:
            # An unknown session has nothing resolved; the route reports it.
            return reach_fields(value)
    flat = _flattened(resolved, flat_sections)
    baseline: dict[str, Any] = {}
    for key, item in value.items():
        if key in SETTING_SECTIONS and isinstance(item, Mapping):
            baseline[key] = resolved.get(key, {})
        elif key == "stage_settings":
            baseline[key] = {
                stage: _flattened(resolved, STAGE_SETTING_SECTIONS.get(str(stage), ()))
                for stage in stages
            }
        elif key in flat:
            baseline[key] = flat[key]
    compared = {**value, "stage_settings": stages} if "stage_settings" in value else value
    return reach_fields(compared, baseline)


def require_inline_session_reach(
    database: Database,
    session_id: str | None,
    value: Any,
    *,
    workspace_id: str | None,
    flat_sections: tuple[str, ...] = (),
    where: str,
) -> None:
    """Refuse inline fields that add reach; without a session every field counts.

    ``workspace_id`` names the workspace whose credentials the run would use.
    With a session and no explicit workspace, the session's workspace is the
    one checked.
    """

    def manages_workspace() -> bool:
        resolved_workspace_id = workspace_id
        if resolved_workspace_id is None and session_id:
            with database.snapshot_session() as session:
                try:
                    resolved_workspace_id = settings_workspace_id(session, session_id=session_id)
                except ValueError:
                    return False
        with database.snapshot_session() as session:
            return actor_manages_workspace(
                session, current_execution_actor.get(), resolved_workspace_id
            )

    found = (
        inline_reach(database, session_id, value, flat_sections=flat_sections)
        if session_id
        else reach_fields(value)
    )
    require_inline_reach(found, manages_workspace=manages_workspace, where=where)


__all__ = ["inline_reach", "require_inline_session_reach"]
