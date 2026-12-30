"""Bounded current performance intent inside an authorized copy snapshot."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from ..db import models as m
from ..plans import performance_entries
from ..plans.speech_plan_context import plan_signature, signature_matches
from ..projects.copy_contracts import project_copy_error
from .copy_performance import MAX_PERFORMANCE_PLANS, freeze_performance_plan_rows

_CHUNK = 500
_SETTINGS = (
    "purpose",
    "annotation_format",
    "context_before",
    "context_after",
    "context_max_chars",
    "batch_size",
    "allow_vocalizations",
    "character_dictionary",
    "base_adopted_plan_id",
    "base_adopted_plan_version",
)


def _chunks(values):
    for start in range(0, len(values), _CHUNK):
        yield values[start : start + _CHUNK]


def capture_current_performance(
    session: Session,
    *,
    rows: Mapping[str, Any],
    max_rows: int,
    allow_performance: bool = True,
) -> tuple[list[dict[str, Any]], int]:
    """Capture matching drafts and the adopted plan; exclude stale draft history.

    An adopted plan whose signature no longer matches is captured too: the codec
    judges it per block, keeping unchanged and still-fitting entries and leaving
    the rest for review.

    The caller proves project authority in this same unit. Headers and limits
    precede units/annotation bodies; no job, usage or response payload is loaded.
    """
    headers = list(
        session.execute(
            select(
                m.PerformancePlan.id,
                m.PerformancePlan.session_id,
                m.PerformancePlan.plan_revision_id,
                m.PerformancePlan.base_signature,
                m.PerformancePlan.status,
                m.PerformancePlan.version,
            )
            .join(
                m.GenerationPlan,
                and_(
                    m.GenerationPlan.session_id == m.PerformancePlan.session_id,
                    m.GenerationPlan.active_revision_id == m.PerformancePlan.plan_revision_id,
                ),
            )
            .where(
                m.PerformancePlan.session_id.in_([row["id"] for row in rows["sessions"]]),
                m.PerformancePlan.status != "superseded",
            )
            .order_by(m.PerformancePlan.created_at, m.PerformancePlan.id)
            .limit(MAX_PERFORMANCE_PLANS + 1)
        ).mappings()
    )
    if len(headers) > MAX_PERFORMANCE_PLANS:
        raise project_copy_error("copy_limit_exceeded")
    if not headers:
        return [], 0
    if not allow_performance:
        return [], len(headers)
    selected = {row["session_id"]: row["active_revision_id"] for row in rows["generation_plans"]}
    signatures: dict[str, str] = {}
    adopted: dict[str, Any] = {}
    candidates = []
    unavailable = 0
    for header in headers:
        sid, revision = header["session_id"], header["plan_revision_id"]
        if header["status"] not in {"draft", "adopted"} or selected.get(sid) != revision:
            unavailable += 1
            continue
        if header["status"] == "adopted":
            if sid in adopted:
                raise project_copy_error("copy_graph_invalid")
            adopted[sid] = header
        if revision not in signatures:
            signatures[revision] = plan_signature(session, revision)
        # A stale adopted plan is judged per block when it is frozen; a stale
        # draft is superseded history and stays out.
        if header["status"] == "draft" and not signature_matches(
            session, revision, header["base_signature"], live=signatures[revision]
        ):
            continue
        candidates.append(header)
    if unavailable:
        return [], unavailable
    if not candidates:
        return [], 0

    identifiers = [row["id"] for row in candidates]
    # A passive analysis lease may exist without an active job. It is never
    # transferred into the destination or mistaken for a reviewed annotation.
    leased = set()
    for chunk in _chunks(identifiers):
        leased.update(
            session.scalars(
                select(m.PerformanceBatch.performance_plan_id)
                .where(
                    m.PerformanceBatch.performance_plan_id.in_(chunk),
                    m.PerformanceBatch.status == "leased",
                    m.PerformanceBatch.lease_expires_at > m.utcnow(),
                )
                .distinct()
            )
        )
    if leased:
        return [], len(leased)

    settings: dict[str, dict[str, Any]] = {}
    counts: dict[str, int] = {}
    plans: dict[str, m.PerformancePlan] = {}
    setting_columns = [m.PerformancePlan.settings_json[key].label(key) for key in _SETTINGS]
    presence_columns = [
        func.json_type(m.PerformancePlan.settings_json, "$." + key).label("_present_" + key)
        for key in _SETTINGS
    ]
    for chunk in _chunks(identifiers):
        projected = session.execute(
            select(
                m.PerformancePlan.id,
                func.json_type(m.PerformancePlan.settings_json).label("_settings_type"),
                *setting_columns,
                *presence_columns,
            ).where(
                m.PerformancePlan.id.in_(chunk), func.json_valid(m.PerformancePlan.settings_json)
            )
        )
        for row in projected.mappings():
            if row["_settings_type"] != "object":
                raise project_copy_error("copy_graph_invalid")
            # SQLite JSON extraction returns booleans as integer 0/1. Rebuild
            # only actual JSON booleans; numeric lookalikes still fail strict
            # schema validation in the finite codec.
            settings[row["id"]] = {
                key: True
                if row["_present_" + key] == "true"
                else False
                if row["_present_" + key] == "false"
                else row[key]
                for key in _SETTINGS
                if row["_present_" + key] is not None
            }
        # A plan's content is its entries, so how many units it holds is a read
        # through the module that owns them.
        for plan in session.scalars(
            select(m.PerformancePlan).where(m.PerformancePlan.id.in_(chunk))
        ):
            plans[plan.id] = plan
            counts[plan.id] = performance_entries.unit_count(session, plan)
    if set(counts) != set(identifiers) or set(settings) != set(identifiers):
        raise project_copy_error("copy_graph_invalid")
    candidates = [header for header in candidates if _current_baseline(header, settings, adopted)]
    identifiers = [row["id"] for row in candidates]
    if sum(counts[key] + 1 for key in identifiers) > max_rows:
        raise project_copy_error("copy_limit_exceeded")
    if not identifiers:
        return [], 0
    annotations: dict[str, dict[str, Any]] = {}
    for chunk in _chunks(identifiers):
        for identifier in chunk:
            # Each plan's own records: a completed batch writes them into the
            # plan's entries, and a batch never replaces a manual one.
            annotations[identifier] = performance_entries.annotations(session, plans[identifier])
    values = []
    baselines = {}
    for header in candidates:
        identifier, sid = header["id"], header["session_id"]
        current = adopted.get(sid)
        values.append(
            {
                **header,
                "settings_json": settings[identifier],
                "units_json": performance_entries.units(session, plans[identifier]),
            }
        )
        baselines[identifier] = (
            current["id"] if current is not None and header["status"] == "draft" else None
        )
    try:
        # The live signatures decide which plans are current: the copied rows
        # carry no lineage, so their own signature cannot.
        current = {
            header["id"]
            for header in candidates
            if signature_matches(
                session,
                header["plan_revision_id"],
                header["base_signature"],
                live=signatures[header["plan_revision_id"]],
            )
        }
        return freeze_performance_plan_rows(
            values,
            rows=rows,
            annotations=annotations,
            base_adopted_plan_ids=baselines,
            current_plan_ids=current,
        ), 0
    except (ValueError, TypeError, KeyError) as error:
        raise project_copy_error("copy_graph_invalid") from error


def _current_baseline(header, settings, adopted) -> bool:
    value = settings[header["id"]]
    if header["status"] != "draft" or "base_adopted_plan_id" not in value:
        return True
    current = adopted.get(header["session_id"])
    return (value["base_adopted_plan_id"], value.get("base_adopted_plan_version")) == (
        (current["id"], current["version"]) if current is not None else (None, None)
    )
