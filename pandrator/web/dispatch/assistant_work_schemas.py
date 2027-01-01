"""What the list of a project's open assistant runs answers."""

from __future__ import annotations

from ..http.schemas import StrictModel
from .assistant_work import AssistantKindName


class AssistantWorkItem(StrictModel):
    kind: AssistantKindName
    id: str
    task: str
    target_language: str | None
    status: str
    completed: int
    total: int
    created_at: str
    last_activity_at: str
    working: bool
    idle: bool
    can_end: bool


class AssistantWorkResponse(StrictModel):
    items: list[AssistantWorkItem]
