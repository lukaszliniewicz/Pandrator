"""What an answer says about a project."""

from __future__ import annotations

from typing import Any

from ..http.http_serialization import model_payload as _model_dict


def session_payload(record) -> dict[str, Any]:
    return _model_dict(
        record,
        (
            "id",
            "project_id",
            "name",
            "storage_key",
            "workflow_kind",
            "interface_mode",
            "source_language",
            "target_language",
            "workflow_preset",
            "included_stages_json",
            "status",
            "revision",
            "created_at",
            "updated_at",
            "trashed_at",
            "purge_after",
        ),
    )
