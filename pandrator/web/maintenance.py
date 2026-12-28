"""Conservative retention for compactable metadata and disposable files."""

from __future__ import annotations

from datetime import timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, delete

from pandrator.runtime import DataPaths

from .database import Database
from .models import (
    AppSettingHistory,
    JobEvent,
    SessionSettingHistory,
    WorkspaceSettingHistory,
    utcnow,
)

RETENTION_DAYS = range(1, 3651)


def check_preferences(value: Any) -> None:
    """Refuse a retention that would silently become another one at the next start."""
    days = value.get("retention_days", 30) if isinstance(value, dict) else 30
    if type(days) is not int or days not in RETENTION_DAYS:
        raise ValueError("Logs and temporary history can be kept for 1 to 3,650 days.")


def apply_retention(database: Database, paths: DataPaths, days: int) -> dict[str, int]:
    days = max(RETENTION_DAYS.start, min(RETENTION_DAYS.stop - 1, int(days)))
    cutoff = utcnow() - timedelta(days=days)
    with database.session() as session:
        events = cast(CursorResult[Any], session.execute(delete(JobEvent).where(JobEvent.created_at < cutoff))).rowcount or 0
        app_history = cast(CursorResult[Any], session.execute(delete(AppSettingHistory).where(AppSettingHistory.created_at < cutoff))).rowcount or 0
        workspace_history = cast(CursorResult[Any], session.execute(delete(WorkspaceSettingHistory).where(WorkspaceSettingHistory.created_at < cutoff))).rowcount or 0
        session_history = cast(CursorResult[Any], session.execute(delete(SessionSettingHistory).where(SessionSettingHistory.created_at < cutoff))).rowcount or 0
    files = 0
    cutoff_timestamp = cutoff.timestamp()
    for root in (paths.temporary, paths.logs):
        resolved_root = root.resolve()
        for candidate in root.rglob("*") if root.is_dir() else ():
            try:
                resolved = candidate.resolve()
                if not resolved.is_relative_to(resolved_root) or not candidate.is_file() or candidate.stat().st_mtime >= cutoff_timestamp:
                    continue
                candidate.unlink()
                files += 1
            except OSError:
                continue
    return {"job_events": events, "app_setting_history": app_history, "workspace_setting_history": workspace_history, "session_setting_history": session_history, "files": files}
