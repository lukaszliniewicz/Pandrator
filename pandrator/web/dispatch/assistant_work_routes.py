"""Which runs of assistants are open in a project."""

from __future__ import annotations

from flask import jsonify

from ..access.contracts import ProjectAction
from ..access.session_policy import require_session_access
from ..http.domain_blueprints import DomainBlueprints
from ..http.route_context import RouteContext
from .assistant_work import open_runs
from .assistant_work_schemas import AssistantWorkItem, AssistantWorkResponse


def register_assistant_work_routes(app: DomainBlueprints, context: RouteContext) -> None:
    database = context.services.database

    @app.get("/api/v1/sessions/<session_id>/assistant-work")
    @context.guards.require_scope("app.read")
    def list_assistant_work(session_id: str):
        with database.snapshot_session() as db_session:
            # A project link is let in only if it manages the project, so it may end runs.
            may_end = context.guards.project_link_context() is not None or (
                ProjectAction.RUN
                in require_session_access(
                    db_session, context.guards.access_context(), session_id
                ).allowed_actions
            )
            items = [
                AssistantWorkItem(
                    kind=run.kind,
                    id=run.id,
                    task=run.task,
                    target_language=run.target_language,
                    status=run.status,
                    completed=run.completed,
                    total=run.total,
                    created_at=run.created_at.isoformat(),
                    last_activity_at=run.last_activity_at.isoformat(),
                    working=run.working,
                    idle=run.idle,
                    # Its result is being written.
                    can_end=may_end and run.status != "finalizing",
                )
                for run in open_runs(db_session, [session_id])
            ]
        return jsonify(AssistantWorkResponse(items=items).model_dump(mode="json"))
