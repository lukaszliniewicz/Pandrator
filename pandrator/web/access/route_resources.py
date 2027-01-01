"""The project a request is about, found from the identifiers in its address.

Accounts and project links share one table and one set of lookups, so a route
belongs to the same project whoever calls it. A route under a session needs no
entry: its session is in the address.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import models as m
from .artifact_policy import require_artifact_access
from .contracts import AccessContext, ProjectAction
from .project_policy import require_project_access
from .session_policy import require_session_access

API_PREFIX = "/api/v1"
SESSION_PREFIX = API_PREFIX + "/sessions/<session_id>"

# Complete registered templates: what the identifier names, and the methods a
# project link may use. Accounts are checked for every method.
ITEM_RULES: dict[str, tuple[str, frozenset[str]]] = {
    "/artifacts/<artifact_id>/content": ("artifact_content", frozenset({"GET"})),
    "/artifacts/<artifact_id>/context": ("artifact", frozenset({"GET"})),
    "/artifacts/<artifact_id>/pdf": ("artifact", frozenset({"GET"})),
    "/artifacts/<artifact_id>/audio-preview": ("artifact", frozenset({"GET", "POST"})),
    "/artifacts/<artifact_id>/video-preview": ("artifact", frozenset({"GET", "POST"})),
    "/artifacts/<artifact_id>/waveform": ("artifact", frozenset({"GET", "POST"})),
    "/artifacts/<artifact_id>/optimization-review": ("artifact", frozenset({"POST"})),
    "/generation-runs/<run_id>": ("generation_run", frozenset({"GET"})),
    "/generation-runs/<run_id>/coverage": ("generation_run", frozenset({"GET"})),
    "/generation-runs/<run_id>/pause": ("generation_run", frozenset({"POST"})),
    "/generation-runs/<run_id>/resume": ("generation_run", frozenset({"POST"})),
    "/generation-runs/<run_id>/cancel": ("generation_run", frozenset({"POST"})),
    "/generation-runs/<run_id>/audio-version/undo": ("generation_run", frozenset({"POST"})),
    "/generation-runs/<run_id>/audio-version/undo-preview": ("generation_run", frozenset({"POST"})),
    "/generation-segments/<segment_id>": ("generation_segment", frozenset({"PATCH"})),
    "/generation-segments/<segment_id>/takes/<take_id>/select": (
        "generation_segment",
        frozenset({"POST"}),
    ),
    "/generation-operations/<operation_id>": ("generation_operation", frozenset({"GET"})),
    "/jobs/<job_id>": ("job", frozenset({"GET"})),
    "/jobs/<job_id>/logs": ("job", frozenset({"GET"})),
    "/jobs/<job_id>/cancel": ("job", frozenset({"POST"})),
    "/jobs/<job_id>/video-tail-decision": ("job", frozenset({"POST"})),
    "/work/<job_id>": ("job", frozenset({"GET"})),
    "/work/<job_id>/events": ("job", frozenset({"GET"})),
    "/work/<job_id>/cancel": ("job", frozenset({"POST"})),
    "/dispatch-runs/<run_id>": ("dispatch_run", frozenset({"GET"})),
    "/dispatch-runs/<run_id>/preview": ("dispatch_run", frozenset({"GET"})),
    "/dispatch-runs/<run_id>/claim": ("dispatch_run", frozenset({"POST"})),
    "/dispatch-runs/<run_id>/terminate": ("dispatch_run", frozenset({"POST"})),
    "/dispatch-batches/<batch_id>/split-boundaries": ("dispatch_batch", frozenset({"POST"})),
    "/dispatch-batches/<batch_id>/renew": ("dispatch_batch", frozenset({"POST"})),
    "/dispatch-batches/<batch_id>/release": ("dispatch_batch", frozenset({"POST"})),
    "/dispatch-batches/<batch_id>/submit": ("dispatch_batch", frozenset({"POST"})),
    "/media-edit-dispatch-runs/<run_id>": ("media_dispatch_run", frozenset({"GET"})),
    "/media-edit-dispatch-runs/<run_id>/claim": ("media_dispatch_run", frozenset({"POST"})),
    "/media-edit-dispatch-runs/<run_id>/terminate": ("media_dispatch_run", frozenset({"POST"})),
    "/media-edit-dispatch-batches/<batch_id>/renew": ("media_dispatch_batch", frozenset({"POST"})),
    "/media-edit-dispatch-batches/<batch_id>/release": (
        "media_dispatch_batch",
        frozenset({"POST"}),
    ),
    "/media-edit-dispatch-batches/<batch_id>/submit": ("media_dispatch_batch", frozenset({"POST"})),
    "/speech-optimization-dispatch-runs/<run_id>": ("speech_dispatch_run", frozenset({"GET"})),
    "/speech-optimization-dispatch-runs/<run_id>/claim": (
        "speech_dispatch_run",
        frozenset({"POST"}),
    ),
    "/speech-optimization-dispatch-runs/<run_id>/terminate": (
        "speech_dispatch_run",
        frozenset({"POST"}),
    ),
    "/speech-optimization-dispatch-batches/<batch_id>/renew": (
        "speech_dispatch_batch",
        frozenset({"POST"}),
    ),
    "/speech-optimization-dispatch-batches/<batch_id>/release": (
        "speech_dispatch_batch",
        frozenset({"POST"}),
    ),
    "/speech-optimization-dispatch-batches/<batch_id>/submit": (
        "speech_dispatch_batch",
        frozenset({"POST"}),
    ),
    "/source-cleaning-dispatch-runs/<run_id>": ("source_dispatch_run", frozenset({"GET"})),
    "/source-cleaning-dispatch-runs/<run_id>/claim": ("source_dispatch_run", frozenset({"POST"})),
    "/source-cleaning-dispatch-runs/<run_id>/terminate": (
        "source_dispatch_run",
        frozenset({"POST"}),
    ),
    "/source-cleaning-dispatch-batches/<batch_id>/renew": (
        "source_dispatch_batch",
        frozenset({"POST"}),
    ),
    "/source-cleaning-dispatch-batches/<batch_id>/release": (
        "source_dispatch_batch",
        frozenset({"POST"}),
    ),
    "/source-cleaning-dispatch-batches/<batch_id>/submit": (
        "source_dispatch_batch",
        frozenset({"POST"}),
    ),
    "/source-cleaning-dispatch-batches/<batch_id>/inspect": (
        "source_dispatch_batch",
        frozenset({"POST"}),
    ),
    "/translation-projects/<project_id>": ("translation_project", frozenset({"GET", "PATCH"})),
    "/translation-projects/<project_id>/exports": ("translation_project", frozenset({"GET"})),
    "/translation-projects/<project_id>/exports/<artifact_id>": (
        "translation_project",
        frozenset(),
    ),
    "/translation-projects/<project_id>/source": ("translation_project", frozenset({"POST"})),
    "/translation-projects/<project_id>/branches": ("translation_project", frozenset({"POST"})),
    "/translation-projects/<project_id>/operations": ("translation_project", frozenset({"GET"})),
    "/translation-projects/<project_id>/operations/preview": (
        "translation_project",
        frozenset({"POST"}),
    ),
    "/translation-project-operations/<operation_id>": ("translation_operation", frozenset({"GET"})),
    "/translation-project-operations/<operation_id>/execute": (
        "translation_operation",
        frozenset({"POST"}),
    ),
    "/translation-project-operations/<operation_id>/cancel": (
        "translation_operation",
        frozenset({"POST"}),
    ),
    "/translation-project-operations/<operation_id>/retry-preview": (
        "translation_operation",
        frozenset({"POST"}),
    ),
    "/translation-project-operations/<operation_id>/exports/bundle": (
        "translation_operation",
        frozenset({"POST"}),
    ),
    "/translation-project-operations/<operation_id>/exports/manifest": (
        "translation_operation",
        frozenset({"GET"}),
    ),
    "/uploads/<upload_id>": ("upload", frozenset({"GET", "DELETE"})),
    "/uploads/<upload_id>/chunks/<int:index>": ("upload", frozenset({"PUT"})),
    "/uploads/<upload_id>/complete": ("upload", frozenset({"POST"})),
    "/workflow-plans/<plan_id>": ("workflow_plan", frozenset({"GET"})),
    "/workflow-plans/<plan_id>/execute": ("workflow_plan", frozenset({"POST"})),
    "/subtitle-evidence/<evidence_id>": ("evidence", frozenset({"GET"})),
    "/generation-runs/<run_id>/repair-timing": ("generation_run", frozenset({"POST"})),
    "/agent-runs/<run_id>/steps": ("agent_run", frozenset({"GET"})),
    "/agent-runs/<run_id>/accept": ("agent_run", frozenset({"POST"})),
    "/agent-runs/<run_id>/resume": ("agent_run", frozenset({"POST"})),
    # For accounts only: a project link may not use these.
    "/translation-projects/<project_id>/settings/<section>": ("translation_project", frozenset()),
    "/translation-branches/<branch_id>/passages": ("translation_branch", frozenset()),
    "/translation-branches/<branch_id>/revisions": ("translation_branch", frozenset()),
    "/translation-branches/<branch_id>/outputs": ("translation_branch", frozenset()),
    "/translation-branches/<branch_id>/holds": ("translation_branch", frozenset()),
    "/translation-branches/<branch_id>/holds/<hold_id>/release": (
        "translation_branch",
        frozenset(),
    ),
    "/projects/<project_id>/copy": ("project", frozenset()),
    "/projects/<project_id>/copy-preview": ("project", frozenset()),
    "/projects/<project_id>/links": ("project", frozenset()),
    "/projects/<project_id>/link-submissions": ("project", frozenset()),
    "/projects/<project_id>/viewers": ("project", frozenset()),
    "/projects/<project_id>/viewers/users": ("project", frozenset()),
    "/projects/<project_id>/viewers/<user_id>": ("project", frozenset()),
    "/projects/<project_id>/viewers/<user_id>/revoke": ("project", frozenset()),
}

# These resources are read in one statement with a rule of their own, which knows
# more than the project: who owns a private job or an upload, and which files
# another project may use.
_CHECKED_WHERE_READ = frozenset({"artifact_content", "generation_operation", "job", "upload"})

# These ask for a scope that changes things but only read, so viewing is enough.
_READ_ONLY_POSTS = frozenset({SESSION_PREFIX + "/settings/resolve"})

_ACTIONS = (
    ("app.run", ProjectAction.RUN),
    ("app.write", ProjectAction.EDIT),
    ("app.cancel", ProjectAction.CANCEL_ANY),
)

_SESSION_ROWS: dict[str, tuple[str, Any]] = {
    "agent_run": ("run_id", m.AgentRun),
    "dispatch_run": ("run_id", m.DispatchRun),
    "evidence": ("evidence_id", m.SubtitleEvidence),
    "generation_run": ("run_id", m.GenerationRun),
    "media_dispatch_run": ("run_id", m.MediaEditDispatchRun),
    "source_dispatch_run": ("run_id", m.SourceCleaningDispatchRun),
    "speech_dispatch_run": ("run_id", m.SpeechOptimizationDispatchRun),
    "workflow_plan": ("plan_id", m.WorkflowExecutionPlan),
}
_BATCH_ROWS: dict[str, tuple[Any, Any]] = {
    "dispatch_batch": (m.DispatchBatch, m.DispatchRun),
    "media_dispatch_batch": (m.MediaEditDispatchBatch, m.MediaEditDispatchRun),
    "source_dispatch_batch": (m.SourceCleaningDispatchBatch, m.SourceCleaningDispatchRun),
    "speech_dispatch_batch": (
        m.SpeechOptimizationDispatchBatch,
        m.SpeechOptimizationDispatchRun,
    ),
}

_NAMES = {
    "agent_run": "Agentic run",
    "artifact": "Artifact",
    "dispatch_batch": "Dispatch batch",
    "dispatch_run": "Dispatch run",
    "document_revision": "Document revision",
    "evidence": "Subtitle evidence",
    "generation_run": "Generation run",
    "generation_segment": "Generation segment",
    "media_dispatch_batch": "Media-edit dispatch batch",
    "media_dispatch_run": "Media-edit dispatch run",
    "project": "Project",
    "source_dispatch_batch": "Source-cleaning dispatch batch",
    "source_dispatch_run": "Source-cleaning dispatch run",
    "speech_dispatch_batch": "Speech-optimisation dispatch batch",
    "speech_dispatch_run": "Speech-optimisation dispatch run",
    "translation_branch": "Translation branch",
    "translation_operation": "Project operation",
    "translation_project": "Translation project",
    "workflow_plan": "Workflow execution plan",
}


def owning_session_id(session: Session, kind: str, arguments: dict[str, Any]) -> str | None:
    """The session of the resource an address names, or None when it does not exist."""
    if kind in _SESSION_ROWS:
        argument, model = _SESSION_ROWS[kind]
        statement = select(model.session_id).where(model.id == arguments[argument])
    elif kind in _BATCH_ROWS:
        batch, run = _BATCH_ROWS[kind]
        statement = (
            select(run.session_id)
            .join(batch, batch.dispatch_run_id == run.id)
            .where(batch.id == arguments["batch_id"])
        )
    elif kind == "generation_segment":
        statement = (
            select(m.GenerationPlan.session_id)
            .join(m.GenerationPlanRevision, m.GenerationPlanRevision.plan_id == m.GenerationPlan.id)
            .join(
                m.GenerationSegment,
                m.GenerationSegment.plan_revision_id == m.GenerationPlanRevision.id,
            )
            .where(m.GenerationSegment.id == arguments["segment_id"])
        )
    elif kind == "document_revision":
        statement = (
            select(m.Document.session_id)
            .join(m.DocumentRevision, m.DocumentRevision.document_id == m.Document.id)
            .where(m.DocumentRevision.id == arguments["revision_id"])
        )
    elif kind == "translation_project":
        statement = select(m.TranslationProject.source_session_id).where(
            m.TranslationProject.id == arguments["project_id"]
        )
    elif kind == "translation_operation":
        operation = m.TranslationProjectOperation
        statement = (
            select(m.TranslationProject.source_session_id)
            .join(operation, operation.project_id == m.TranslationProject.id)
            .where(operation.id == arguments["operation_id"])
        )
    else:
        raise KeyError(kind)
    with session.no_autoflush:
        return session.scalar(statement)


def is_project_route(rule: str) -> bool:
    """Whether the address names a project, or something that belongs to one."""
    return rule.startswith(SESSION_PREFIX) or rule.removeprefix(API_PREFIX) in ITEM_RULES


def route_action(rule: str, scopes: Collection[str]) -> ProjectAction:
    """What the route does to the project, from the scope it asks of the caller."""
    if rule in _READ_ONLY_POSTS:
        return ProjectAction.READ
    return next((action for scope, action in _ACTIONS if scope in scopes), ProjectAction.READ)


def require_route_access(
    session: Session,
    context: AccessContext,
    rule: str,
    arguments: dict[str, Any],
    scopes: Collection[str],
) -> str | None:
    """Refuse a request about a project its caller may not see, or only view.

    KeyError means that the caller gets the answer for something that does not
    exist, AccessDenied that viewing does not allow the action. Returns the session
    that the address is about, as far as it was looked up here.
    """
    action = route_action(rule, scopes)
    if rule.startswith(SESSION_PREFIX):
        require_session_access(session, context, arguments["session_id"], action)
        return arguments["session_id"]
    kind = ITEM_RULES[rule.removeprefix(API_PREFIX)][0]
    if kind in _CHECKED_WHERE_READ:
        return None
    try:
        return _require_item_access(session, context, kind, arguments, action)
    except KeyError as error:
        raise KeyError(f"{_NAMES[kind]} not found.") from error


def _require_item_access(
    session: Session,
    context: AccessContext,
    kind: str,
    arguments: dict[str, Any],
    action: ProjectAction,
) -> str | None:
    if kind == "project":
        return require_project_access(
            session, context, arguments["project_id"], action
        ).source_session_id
    if kind == "artifact":
        artifact = require_artifact_access(session, context, arguments["artifact_id"])
        # Without a project it is a file of the workspace, and the handler checks the action.
        if artifact.project_id is not None and action is not ProjectAction.READ:
            require_project_access(session, context, artifact.project_id, action)
        return artifact.session_id
    if kind == "translation_branch":
        # The project decides who may, and the request is about its one language.
        source_id, branch_id = _branch_sessions(session, arguments["branch_id"])
        require_session_access(session, context, source_id, action)
        return branch_id
    session_id = owning_session_id(session, kind, arguments)
    if session_id is None and kind == "translation_project":
        # The handler tells someone who may see the session that this is its identifier.
        session_id, action = arguments["project_id"], ProjectAction.READ
    if session_id is None:
        raise KeyError(kind)
    require_session_access(session, context, session_id, action)
    return session_id


def _branch_sessions(session: Session, branch_id: str) -> tuple[str, str]:
    """The source of a language project and the session of one of its languages."""
    with session.no_autoflush:
        found = session.execute(
            select(m.TranslationProject.source_session_id, m.TranslationProjectBranch.session_id)
            .join(
                m.TranslationProjectBranch,
                m.TranslationProjectBranch.project_id == m.TranslationProject.id,
            )
            .where(m.TranslationProjectBranch.id == branch_id)
        ).one_or_none()
    if found is None:
        raise KeyError("translation_branch")
    return found.source_session_id, found.session_id


__all__ = [
    "API_PREFIX",
    "ITEM_RULES",
    "SESSION_PREFIX",
    "is_project_route",
    "owning_session_id",
    "require_route_access",
    "route_action",
]
