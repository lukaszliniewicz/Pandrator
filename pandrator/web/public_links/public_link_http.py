"""Closed HTTP operation policy for explicitly selected project-link credentials."""

from __future__ import annotations

import hashlib
import re
import secrets
from collections.abc import Callable
from typing import Any
from uuid import UUID

from sqlalchemy import select, true
from sqlalchemy.orm import Session

from ..access.artifact_policy import require_artifact_access, require_artifact_content_access
from ..access.contracts import AccessContext
from ..access.job_policy import require_job_access
from ..access.route_resources import API_PREFIX as _PREFIX
from ..access.route_resources import ITEM_RULES, owning_session_id
from ..access.route_resources import SESSION_PREFIX as _SESSION_PREFIX
from ..access.session_policy import require_session_access
from ..accounts.actor_authorization import require_actor_in_session
from ..db import models as m
from ..db.database import Database
from ..http.change_feed import note_changed_session
from ..sounds.sound_project_models import ProjectSoundCue, ProjectSoundPlan
from .contracts import LINK_SCOPES, ProjectLinkContext, PublicLinkError
from .models import ProjectLink
from .review_material import playable_files


def _uuid(value: object) -> str:
    if type(value) is not str:
        raise PublicLinkError("invalid_link_selector")
    try:
        return str(UUID(value))
    except (ValueError, AttributeError):
        raise PublicLinkError("invalid_link_selector") from None


def _values(mapping: Any, name: str) -> list[Any]:
    if hasattr(mapping, "getlist"):
        return list(mapping.getlist(name))
    value = mapping.get(name)
    return [] if value is None else [value]


def selector(request: Any) -> str | None:
    header = _values(request.headers, "X-Pandrator-Project-Link")
    query = _values(request.args, "project_link_id")
    if len(header) > 1 or len(query) > 1:
        raise PublicLinkError("invalid_link_selector")
    selected_header = _uuid(header[0]) if header else None
    selected_query = _uuid(query[0]) if query else None
    if selected_header and selected_query and selected_header != selected_query:
        raise PublicLinkError("link_selector_conflict")
    return selected_header or selected_query


def cookie_name(link_id: str) -> str:
    return "pandrator_link_" + UUID(_uuid(link_id)).hex


def csrf_valid(context: ProjectLinkContext, supplied: object) -> bool:
    return (
        type(supplied) is str
        and 0 < len(supplied) <= 256
        and secrets.compare_digest(
            hashlib.sha256(supplied.encode("utf-8")).hexdigest(), context.csrf_hash
        )
    )


# These are complete registered templates, never prefix permissions. A new route is
# entered here with its proof, or in the list of deliberate refusals in
# tests/test_public_link_http_policy.py, which fails until one of the two is done.
# The routes of other resources, with the methods a link may use, are ITEM_RULES.
_SESSION_RULES: dict[str, frozenset[str]] = {
    "": frozenset({"GET", "PATCH", "DELETE"}),
    "/restore": frozenset({"POST"}),
    "/agent-runs": frozenset({"GET", "POST"}),
    "/audiobook-generation-preparation": frozenset({"POST"}),
    "/audiobook-segmentation-preview": frozenset({"POST"}),
    "/audiobook-setup": frozenset({"GET", "PATCH"}),
    "/voice-setup": frozenset({"GET", "PATCH"}),
    "/transcription-readiness": frozenset({"POST"}),
    "/speech-plan/preview": frozenset({"POST"}),
    "/speech-plan/selection": frozenset({"POST"}),
    "/speech-plan/selection-preview": frozenset({"POST"}),
    "/speech-plan/selection-context": frozenset({"POST"}),
    "/speech-plan/selection-batch": frozenset({"POST"}),
    "/speech-plan/selection-batch-preview": frozenset({"POST"}),
    "/sources/<artifact_id>/left-out": frozenset({"GET"}),
    "/sources/<artifact_id>/left-out/restore": frozenset({"POST"}),
    "/generation-plan": frozenset({"POST"}),
    "/generation-plan/topology": frozenset({"POST"}),
    "/generation-plan/topology/batch": frozenset({"POST"}),
    "/generation-plan/revisions": frozenset({"GET"}),
    "/generation-plan/revisions/<revision_id>": frozenset({"GET"}),
    "/generation-plan/repair-batches/<batch_id>": frozenset({"GET"}),
    "/generation-plan/repair-batches/<batch_id>/undo": frozenset({"POST"}),
    "/generation-plan/history": frozenset({"GET"}),
    "/generation-plan/status": frozenset({"GET"}),
    "/generation-plan/prepare": frozenset({"POST"}),
    "/generation-plan/select": frozenset({"POST"}),
    "/generation-plan/review": frozenset({"POST"}),
    "/export-audio": frozenset({"GET"}),
    "/generation-controls": frozenset({"GET", "PUT"}),
    "/generation-admissions": frozenset({"POST"}),
    "/generation-recast": frozenset({"POST"}),
    "/generation-recast/preview": frozenset({"POST"}),
    "/generation-runs": frozenset({"GET", "POST"}),
    "/generation-runs/preview": frozenset({"POST"}),
    "/generation-segments": frozenset({"GET", "PATCH"}),
    "/generation/summary": frozenset({"GET"}),
    "/media-edit": frozenset({"GET", "PUT"}),
    "/media-edit/boundary": frozenset({"PATCH"}),
    "/media-edit/cuts": frozenset({"GET"}),
    "/media-edit/prepare": frozenset({"POST"}),
    "/media-edit/propose": frozenset({"POST"}),
    "/media-edit/render": frozenset({"POST"}),
    "/outcome-plan": frozenset({"GET", "PUT"}),
    "/output-assemblies": frozenset({"POST"}),
    "/output-assemblies/latest": frozenset({"GET"}),
    "/output-mix-preview": frozenset({"POST"}),
    "/outputs/<artifact_id>": frozenset({"DELETE"}),
    "/pdf/apply": frozenset({"POST"}),
    "/settings/<section>": frozenset({"GET", "PUT", "PATCH"}),
    "/settings/resolve": frozenset({"POST"}),
    "/sound-plan": frozenset({"GET"}),
    "/sound-plan/cues": frozenset({"POST"}),
    "/sound-plan/cues/<cue_id>": frozenset({"PATCH", "DELETE"}),
    "/sound-plan/restore": frozenset({"POST"}),
    "/sound-plan/render": frozenset({"POST"}),
    "/sound-plan/resolve": frozenset({"POST"}),
    "/sound-plan/mix": frozenset({"GET"}),
    "/documents": frozenset({"GET"}),
    "/sources": frozenset({"GET", "POST"}),
    "/sources/<attachment_id>": frozenset({"DELETE"}),
    "/sources/adopt-subtitles": frozenset({"POST"}),
    "/sources/align-subtitles": frozenset({"POST"}),
    "/sources/change": frozenset({"POST"}),
    "/sources/change-preview": frozenset({"POST"}),
    "/sources/confirm-timing": frozenset({"POST"}),
    "/sources/reuse": frozenset({"POST"}),
    "/sources/status": frozenset({"GET"}),
    "/sources/<artifact_id>/passages": frozenset({"GET"}),
    "/sources/<artifact_id>/passages/preview": frozenset({"POST"}),
    "/sources/<artifact_id>/passages/rebuild": frozenset({"POST"}),
    "/stages/<stage_key>/artifacts": frozenset({"GET"}),
    "/stages/<stage_key>/artifacts/<artifact_id>": frozenset({"DELETE"}),
    "/stages/<stage_key>/impact": frozenset({"GET"}),
    "/stages/<stage_key>/run": frozenset({"POST"}),
    "/stages/<stage_key>/selection": frozenset({"PUT"}),
    "/stages/<stage_key>/settings-mismatches": frozenset({"GET"}),
    "/subtitles": frozenset({"GET"}),
    "/subtitles/catalog": frozenset({"GET"}),
    "/subtitles/review": frozenset({"GET"}),
    "/subtitles/<stage>/review": frozenset({"POST"}),
    "/subtitles/<stage>/passage-review": frozenset({"POST"}),
    "/subtitles/<stage>/rows": frozenset({"POST"}),
    "/subtitles/<stage>/layout": frozenset({"POST"}),
    "/subtitles/split-boundaries": frozenset({"POST"}),
    "/subtitle-evidence": frozenset({"GET", "POST"}),
    "/subtitle-evidence/<evidence_id>/resolve": frozenset({"POST"}),
    "/workflow": frozenset({"GET"}),
    "/workflow-inputs": frozenset({"GET", "PUT"}),
    "/workflow-inputs/speech-optimization": frozenset({"POST"}),
    "/workflow-plans": frozenset({"POST"}),
    "/translation-project": frozenset({"GET", "POST"}),
    "/assistant-work": frozenset({"GET"}),
    "/dispatch-runs": frozenset({"GET", "POST"}),
    "/speech-optimization-dispatch-runs": frozenset({"GET", "POST"}),
    "/source-cleaning-dispatch-runs": frozenset({"GET", "POST"}),
    "/media-edit-dispatch-runs": frozenset({"GET", "POST"}),
    "/comparison-exports": frozenset({"POST"}),
    "/performance-plans": frozenset({"GET", "POST"}),
    "/performance-plans/<plan_id>": frozenset({"GET", "PATCH"}),
    "/performance-plans/<plan_id>/adopt": frozenset({"POST"}),
    "/performance-plans/<plan_id>/analyse": frozenset({"POST"}),
    "/performance-plans/<plan_id>/preview": frozenset({"POST"}),
    "/performance-plans/<plan_id>/claim": frozenset({"POST"}),
    "/performance-plans/<plan_id>/batches/<batch_id>/submit": frozenset({"POST"}),
    "/performance-plans/<plan_id>/batches/<batch_id>/renew": frozenset({"POST"}),
    "/performance-plans/<plan_id>/batches/<batch_id>/release": frozenset({"POST"}),
}
_COLLECTION_RULES = frozenset(
    {
        "/capabilities",
        "/parameter-definitions",
        "/sessions",
        "/jobs",
        "/events",
        "/events/snapshot",
        "/artifacts",
    }
)


def _denied() -> PublicLinkError:
    return PublicLinkError("link_operation_denied", 403)


def _unsafe_keys(
    value: Any, *, allow_lease_token: bool = False, allow_impact_token: bool = False
) -> bool:
    pending = [value]
    count = 0
    while pending:
        current = pending.pop()
        count += 1
        if count > 10000:
            return True
        if isinstance(current, dict):
            for key, child in current.items():
                if not isinstance(key, str):
                    return True
                lowered = key.lower()
                if lowered in {
                    "path",
                    "base_url",
                    "api_key",
                    "credentials",
                    "endpoint",
                    "credential_id",
                } or lowered.endswith(("_path", "_url", "_token")):
                    if not (
                        current is value
                        and (
                            (allow_lease_token and key == "lease_token")
                            or (allow_impact_token and key == "impact_token")
                        )
                    ):
                        return True
                if isinstance(child, (dict, list)):
                    pending.append(child)
        elif isinstance(current, list):
            pending.extend(current)
    return False


def _identifier(value: Any) -> str:
    if type(value) is not str or not value or len(value) > 80 or value != value.strip():
        raise _denied()
    return value


def _prove_session(
    session: Session, context: ProjectLinkContext, session_id: Any, *, in_trash: bool = False
) -> str:
    identifier = _identifier(session_id)
    require_session_access(
        session,
        AccessContext(context.actor),
        identifier,
        expected_project_id=context.link["project_id"],
    )
    if (
        session.scalar(
            select(m.SessionRecord.id).where(
                m.SessionRecord.id == identifier,
                true() if in_trash else m.SessionRecord.trashed_at.is_(None),
            )
        )
        is None
    ):
        raise _denied()
    return identifier


def _prove_artifact(
    session: Session,
    context: ProjectLinkContext,
    artifact_id: Any,
    expected_session_id: str | None = None,
) -> None:
    artifact = require_artifact_access(
        session, AccessContext(context.actor), _identifier(artifact_id)
    )
    if artifact.project_id != context.link["project_id"] or (
        expected_session_id is not None and artifact.session_id != expected_session_id
    ):
        raise _denied()
    if artifact.session_id is not None:
        _prove_session(session, context, artifact.session_id)


def _prove_item(
    session: Session, context: ProjectLinkContext, kind: str, arguments: dict[str, Any]
) -> str | None:
    if kind == "artifact_content":
        require_artifact_content_access(
            session, AccessContext(context.actor), _identifier(arguments["artifact_id"])
        )
        return None
    if kind == "artifact":
        _prove_artifact(session, context, arguments["artifact_id"])
        return None
    if kind == "upload":
        # Prove retained headers before any private body, stream or filesystem access.
        row = session.execute(
            select(
                m.UploadSessionRecord.id,
                m.UploadSessionRecord.session_id,
                m.UploadSessionRecord.project_id,
                m.UploadSessionRecord.workspace_id,
            ).where(m.UploadSessionRecord.id == _identifier(arguments["upload_id"]))
        ).one_or_none()
        if (
            row is None
            or not row.session_id
            or not row.project_id
            or not row.workspace_id
            or row.project_id != context.link["project_id"]
        ):
            raise _denied()
        expected_workspace = session.scalar(
            select(m.Project.workspace_id).where(m.Project.id == context.link["project_id"])
        )
        if row.workspace_id != expected_workspace:
            raise _denied()
        return _prove_session(session, context, row.session_id)
    if kind in {"job", "generation_operation"}:
        identifier = arguments["job_id"] if kind == "job" else arguments["operation_id"]
        job = require_job_access(session, AccessContext(context.actor), _identifier(identifier))
        if job.project_id != context.link["project_id"]:
            raise _denied()
        if kind == "generation_operation" and job.kind not in {
            "generation.admit",
            "generation.run",
        }:
            raise _denied()
        if job.session_id is not None:
            return _prove_session(session, context, job.session_id)
        return None
    return _prove_session(session, context, owning_session_id(session, kind, arguments))


def _secondary(
    session: Session,
    context: ProjectLinkContext,
    rule: str,
    arguments: dict[str, Any],
    primary_session: str | None,
) -> None:
    """Check nested identifiers against the proved primary parent, never just existence."""
    if "session_id" in arguments:
        if "artifact_id" in arguments:
            _prove_artifact(session, context, arguments["artifact_id"], primary_session)
        if (
            "revision_id" in arguments
            and _plan_revision_session(session, arguments["revision_id"]) != primary_session
        ):
            raise _denied()
        if "attachment_id" in arguments:
            actual = session.scalar(
                select(m.SessionSource.session_id).where(
                    m.SessionSource.id == _identifier(arguments["attachment_id"])
                )
            )
            if actual != primary_session:
                raise _denied()
        if "evidence_id" in arguments:
            actual = session.scalar(
                select(m.SubtitleEvidence.session_id).where(
                    m.SubtitleEvidence.id == _identifier(arguments["evidence_id"])
                )
            )
            if actual != primary_session:
                raise _denied()
        if "cue_id" in arguments:
            actual = session.scalar(
                select(ProjectSoundPlan.session_id)
                .join(ProjectSoundCue, ProjectSoundCue.plan_id == ProjectSoundPlan.id)
                .where(
                    ProjectSoundCue.logical_id == _identifier(arguments["cue_id"]),
                    ProjectSoundPlan.session_id == primary_session,
                )
                .limit(1)
            )
            if actual != primary_session:
                raise _denied()
        if "plan_id" in arguments:
            actual = session.scalar(
                select(m.PerformancePlan.session_id).where(
                    m.PerformancePlan.id == _identifier(arguments["plan_id"])
                )
            )
            if actual != primary_session:
                raise _denied()
        if "batch_id" in arguments:
            if "/performance-plans/" in rule:
                actual = session.scalar(
                    select(m.PerformanceBatch.performance_plan_id).where(
                        m.PerformanceBatch.id == _identifier(arguments["batch_id"])
                    )
                )
                if actual != arguments.get("plan_id"):
                    raise _denied()
            elif "/generation-plan/repair-batches/" in rule:
                # Repair batch IDs are their source_generation_run_id in immutable revision metadata.
                actual = session.scalar(
                    select(m.GenerationRun.session_id).where(
                        m.GenerationRun.id == _identifier(arguments["batch_id"])
                    )
                )
                if actual != primary_session:
                    raise _denied()
            else:
                raise _denied()
    if "take_id" in arguments:
        take = session.get(m.AudioTake, _identifier(arguments["take_id"]), populate_existing=True)
        if take is None or take.generation_segment_id != arguments.get("segment_id"):
            raise _denied()
        if take.artifact_id:
            _prove_artifact(session, context, take.artifact_id, primary_session)
        if take.generation_run_id:
            actual = session.scalar(
                select(m.GenerationRun.session_id).where(
                    m.GenerationRun.id == take.generation_run_id
                )
            )
            if actual != primary_session:
                raise _denied()


def _plan_revision_session(session: Session, revision_id: Any) -> str | None:
    return session.scalar(
        select(m.GenerationPlan.session_id)
        .join(m.GenerationPlanRevision, m.GenerationPlanRevision.plan_id == m.GenerationPlan.id)
        .where(m.GenerationPlanRevision.id == _identifier(revision_id))
    )


# Identifiers inside a request, and how the project they belong to is found.
_BODY_PARENTS: dict[str, Callable[[Session, Any], str | None]] = {
    "revision_id": _plan_revision_session,
    "speech_plan_revision_id": _plan_revision_session,
    "segment_id": lambda session, value: owning_session_id(
        session, "generation_segment", {"segment_id": _identifier(value)}
    ),
    "generation_run_id": lambda session, value: owning_session_id(
        session, "generation_run", {"run_id": _identifier(value)}
    ),
    "settings_source_run_id": lambda session, value: owning_session_id(
        session, "generation_run", {"run_id": _identifier(value)}
    ),
}
# The requests whose identifiers are proved here, before the service reads them.
_PROVED_BODIES = frozenset(
    {
        _SESSION_PREFIX + "/agent-runs",
        _SESSION_PREFIX + "/audiobook-generation-preparation",
        _SESSION_PREFIX + "/speech-plan/preview",
        _SESSION_PREFIX + "/speech-plan/selection",
        _SESSION_PREFIX + "/speech-plan/selection-preview",
        _SESSION_PREFIX + "/speech-plan/selection-context",
        _SESSION_PREFIX + "/speech-plan/selection-batch",
        _SESSION_PREFIX + "/speech-plan/selection-batch-preview",
    }
)


def _prove_body(session: Session, context: ProjectLinkContext, session_id: str, body: Any) -> None:
    """Every identifier in the request belongs to the project the link was given for."""
    if not isinstance(body, dict):
        return
    changes = body.get("changes")
    for part in [body, *(changes if isinstance(changes, list) else [])]:
        if not isinstance(part, dict):
            raise _denied()
        for key, parent in _BODY_PARENTS.items():
            if part.get(key) is not None and parent(session, part[key]) != session_id:
                raise _denied()
        if part.get("source_artifact_id") is not None:
            _prove_artifact(session, context, part["source_artifact_id"], session_id)


def _single(mapping: Any, key: str) -> Any:
    values = _values(mapping, key)
    if len(values) != 1:
        raise _denied()
    return values[0]


def request_allowed(request: Any, link_context: ProjectLinkContext, db: Database) -> bool:
    """Intersect a fixed operation boundary with fresh existing resource policies."""
    if (
        type(link_context) is not ProjectLinkContext
        or link_context.actor.principal_kind != "project_link"
    ):
        raise _denied()
    if selector(request) != link_context.link.get("id"):
        raise _denied()
    registered = getattr(request, "url_rule", None)
    rule = getattr(registered, "rule", None)
    if type(rule) is not str or not rule.startswith(_PREFIX + "/"):
        raise _denied()
    method = request.method.upper()
    if method == "HEAD":
        method = "GET"
    arguments = dict(request.view_args or {})
    template_arguments = set(re.findall(r"<(?:(?:[^:<>]+):)?([^<>]+)>", rule))
    if set(arguments) != template_arguments:
        raise _denied()
    mode = link_context.link.get("mode")
    if type(mode) is not str or link_context.actor.scopes != LINK_SCOPES.get(mode):
        raise _denied()
    own_link = arguments.get("link_id") == link_context.link.get("id")
    common = (rule == _PREFIX + "/auth/status" and method == "GET") or (
        rule == _PREFIX + "/public-links/<link_id>/logout" and method == "POST" and own_link
    )
    review = (
        mode == "review_translation"
        and own_link
        and (
            (rule == _PREFIX + "/public-links/<link_id>/review" and method == "GET")
            or (
                rule == _PREFIX + "/public-links/<link_id>/submissions"
                and method in {"GET", "POST"}
            )
            or (
                rule == _PREFIX + "/public-links/<link_id>/submissions/<submission_id>"
                and method == "GET"
            )
        )
    )
    suffix = rule[len(_PREFIX) :]
    # Reviewers may play the one video that their link names, proved below.
    reviewed_video = (
        mode == "review_translation"
        and suffix == "/artifacts/<artifact_id>/content"
        and method == "GET"
    )
    session_methods = (
        _SESSION_RULES.get(rule[len(_SESSION_PREFIX) :])
        if rule.startswith(_SESSION_PREFIX)
        else None
    )
    item = ITEM_RULES.get(suffix)
    collection = suffix in _COLLECTION_RULES and method == "GET"
    catalogue = (
        rule == _PREFIX + "/public-links/<link_id>/services/<kind>"
        and method == "GET"
        and own_link
        and arguments.get("kind") in {"tts", "stt"}
    ) or (suffix == "/subtitle-evidence/routes" and method == "GET")
    upload = suffix in {"/uploads", "/uploads/init"} and method == "POST"
    if not common and not review and not reviewed_video:
        if mode != "manage_project" or not (
            (session_methods is not None and method in session_methods)
            or (item is not None and method in item[1])
            or collection
            or catalogue
            or upload
        ):
            raise _denied()
    body = request.get_json(silent=True)
    form = getattr(request, "form", {})
    try:
        with db.snapshot_session() as session:
            require_actor_in_session(session, link_context.actor, required_scopes={"app.read"})
            if reviewed_video:
                link = session.get(ProjectLink, link_context.link["id"], populate_existing=True)
                if link is None or arguments["artifact_id"] not in playable_files(session, link):
                    raise _denied()
            primary_session = None
            if (
                session_methods is not None
                and method in session_methods
                and not common
                and not review
            ):
                primary_session = _prove_session(
                    session,
                    link_context,
                    arguments["session_id"],
                    in_trash=rule == _SESSION_PREFIX + "/restore",
                )
                if (
                    rule == _SESSION_PREFIX
                    and method == "DELETE"
                    and primary_session == link_context.link.get("root_session_id")
                ):
                    # The project itself: the link would end with it, and nobody
                    # who came through the link could bring it back.
                    raise _denied()
                if rule in _PROVED_BODIES:
                    _prove_body(session, link_context, primary_session, body)
            elif item is not None and method in item[1] and not common and not review:
                primary_session = _prove_item(session, link_context, item[0], arguments)
            elif catalogue:
                primary_session = _prove_session(
                    session, link_context, _single(request.args, "session_id")
                )
            elif upload:
                json_session = body.get("session_id") if isinstance(body, dict) else None
                form_sessions = _values(form, "session_id")
                if len(form_sessions) > 1 or (
                    json_session is not None and form_sessions and json_session != form_sessions[0]
                ):
                    raise _denied()
                selected_session = (
                    json_session
                    if json_session is not None
                    else form_sessions[0]
                    if form_sessions
                    else None
                )
                primary_session = _prove_session(session, link_context, selected_session)
                query_sessions = _values(request.args, "session_id")
                if query_sessions and query_sessions != [primary_session]:
                    raise _denied()
            _secondary(session, link_context, rule, arguments, primary_session)
            lease_route = (
                item is not None
                and item[0]
                in {
                    "dispatch_batch",
                    "media_dispatch_batch",
                    "speech_dispatch_batch",
                    "source_dispatch_batch",
                }
            ) or (
                session_methods is not None
                and "/performance-plans/<plan_id>/batches/<batch_id>/" in rule
            )
            if (
                _unsafe_keys(
                    body,
                    allow_lease_token=lease_route,
                    allow_impact_token=(
                        rule == _SESSION_PREFIX + "/sources/change"
                        and method == "POST"
                        and primary_session is not None
                    ),
                )
                or _unsafe_keys(dict(form))
                or _unsafe_keys(dict(request.args))
            ):
                raise _denied()
    except (PermissionError, KeyError, TypeError, ValueError):
        raise _denied() from None
    note_changed_session(primary_session)
    return True
