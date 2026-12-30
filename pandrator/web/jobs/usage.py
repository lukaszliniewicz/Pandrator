"""SQL aggregation of provider usage displayed in the workspace UI."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Collection, Iterable

from sqlalchemy import and_, case, func, literal, or_, select

from ..db.models import UsageEvent


@dataclass(slots=True)
class UsageStage:
    """One stage's share of a usage summary."""

    stage: str
    cost_usd: float = 0.0
    event_count: int = 0
    priced_event_count: int = 0
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "cost_usd": self.cost_usd,
            "event_count": self.event_count,
            "priced_event_count": self.priced_event_count,
            "input_tokens": self.input_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "output_tokens": self.output_tokens,
        }


@dataclass(slots=True)
class UsageSummary:
    """The compact usage fields every payload and SQL summary shares."""

    total_cost_usd: float | None = None
    event_count: int = 0
    priced_event_count: int = 0
    has_unpriced_usage: bool = False
    commercial: bool = False
    estimated: bool = False
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    model_ids: list[str] = field(default_factory=list)
    stages: list[UsageStage] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "total_cost_usd": self.total_cost_usd,
            "event_count": self.event_count,
            "priced_event_count": self.priced_event_count,
            "has_unpriced_usage": self.has_unpriced_usage,
            "commercial": self.commercial,
            "estimated": self.estimated,
            "input_tokens": self.input_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "model_ids": sorted(self.model_ids),
            "stages": [stage.as_dict() for stage in sorted(self.stages, key=lambda s: s.stage)],
        }


def _usage_aggregate_columns() -> tuple[Any, ...]:
    """The compact expression list every SQL usage summary shares."""

    stage = func.coalesce(func.nullif(UsageEvent.stage, ""), "other")
    commercial_flag = UsageEvent.raw_usage_json["commercial"].as_boolean()
    estimated_flag = UsageEvent.raw_usage_json["estimated"].as_boolean()
    return (
        stage.label("stage"),
        UsageEvent.model_id.label("model_id"),
        func.count(UsageEvent.id).label("event_count"),
        func.sum(case((UsageEvent.cost_usd.is_not(None), 1), else_=0)).label("priced_event_count"),
        func.sum(case((UsageEvent.cost_usd.is_not(None), UsageEvent.cost_usd), else_=0.0)).label(
            "cost_usd"
        ),
        func.sum(func.coalesce(UsageEvent.input_tokens, 0)).label("input_tokens"),
        func.sum(func.coalesce(UsageEvent.cached_input_tokens, 0)).label("cached_input_tokens"),
        func.sum(func.coalesce(UsageEvent.output_tokens, 0)).label("output_tokens"),
        func.max(case((commercial_flag.is_(True), 1), else_=0)).label("commercial"),
        func.max(
            case(
                (
                    and_(commercial_flag.is_(True), UsageEvent.cost_usd.is_(None)),
                    1,
                ),
                else_=0,
            )
        ).label("has_unpriced_usage"),
        func.max(case((estimated_flag.is_(True), 1), else_=0)).label("estimated"),
    )


def sql_usage_rows(
    session,
    *,
    session_id: str | None = None,
    generation_run_id: str | None = None,
    generation_run_ids: Collection[str] | None = None,
    extra_filter: Any = None,
) -> list[Any]:
    """Aggregate usage events in SQL by run, stage and model, without ORM rows."""

    stage = func.coalesce(func.nullif(UsageEvent.stage, ""), "other")
    columns: list[Any] = [UsageEvent.generation_run_id.label("generation_run_id")]
    columns.extend(_usage_aggregate_columns())
    query = select(*columns)
    if session_id is not None:
        query = query.where(UsageEvent.session_id == session_id)
    if generation_run_id is not None:
        query = query.where(UsageEvent.generation_run_id == generation_run_id)
    elif generation_run_ids is not None:
        query = query.where(UsageEvent.generation_run_id.in_(generation_run_ids))
    if extra_filter is not None:
        query = query.where(extra_filter)
    return list(
        session.execute(query.group_by(UsageEvent.generation_run_id, stage, UsageEvent.model_id))
    )


def _summary_from_sql_row(row: Any) -> UsageSummary:
    """Turn one SQL aggregate row into a small summary with one stage."""

    priced = int(row.priced_event_count or 0)
    cost = float(row.cost_usd or 0.0) if priced else None
    input_tokens = int(row.input_tokens or 0)
    cached_input_tokens = int(row.cached_input_tokens or 0)
    output_tokens = int(row.output_tokens or 0)
    model_id = str(row.model_id or "")
    return UsageSummary(
        total_cost_usd=cost,
        event_count=int(row.event_count or 0),
        priced_event_count=priced,
        has_unpriced_usage=bool(row.has_unpriced_usage),
        commercial=bool(row.commercial),
        estimated=bool(row.estimated),
        input_tokens=input_tokens,
        cached_input_tokens=cached_input_tokens,
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens,
        model_ids=[model_id] if model_id.strip() else [],
        stages=[
            UsageStage(
                stage=str(row.stage or "other"),
                cost_usd=cost or 0.0,
                event_count=int(row.event_count or 0),
                priced_event_count=priced,
                input_tokens=input_tokens,
                cached_input_tokens=cached_input_tokens,
                output_tokens=output_tokens,
            )
        ],
    )


def combine_usage_summaries(summaries: Iterable[UsageSummary]) -> UsageSummary:
    """Add whole usage summaries. The only addition of usage in this module."""

    total_cost = 0.0
    priced = 0
    event_count = 0
    input_tokens = 0
    cached_input_tokens = 0
    output_tokens = 0
    commercial = False
    unpriced_commercial = False
    estimated = False
    model_ids: set[str] = set()
    stages: dict[str, UsageStage] = {}
    for summary in summaries:
        event_count += summary.event_count
        priced += summary.priced_event_count
        total_cost += summary.total_cost_usd or 0.0
        input_tokens += summary.input_tokens
        cached_input_tokens += summary.cached_input_tokens
        output_tokens += summary.output_tokens
        commercial = commercial or summary.commercial
        unpriced_commercial = unpriced_commercial or summary.has_unpriced_usage
        estimated = estimated or summary.estimated
        model_ids.update(summary.model_ids)
        for stage in summary.stages:
            target = stages.setdefault(stage.stage, UsageStage(stage=stage.stage))
            target.cost_usd += stage.cost_usd
            target.event_count += stage.event_count
            target.priced_event_count += stage.priced_event_count
            target.input_tokens += stage.input_tokens
            target.cached_input_tokens += stage.cached_input_tokens
            target.output_tokens += stage.output_tokens
    return UsageSummary(
        total_cost_usd=total_cost if priced else None,
        event_count=event_count,
        priced_event_count=priced,
        has_unpriced_usage=unpriced_commercial,
        commercial=commercial,
        estimated=estimated,
        input_tokens=input_tokens,
        cached_input_tokens=cached_input_tokens,
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens,
        model_ids=sorted(model_ids),
        stages=list(stages.values()),
    )


def sql_usage_summary(
    session,
    *,
    session_id: str | None = None,
    generation_run_id: str | None = None,
    generation_run_ids: Collection[str] | None = None,
    extra_filter: Any = None,
    by_run: bool = False,
) -> dict[str, Any] | None:
    """One SQL summary for one scope, or a mapping keyed by generation run ID."""

    rows = sql_usage_rows(
        session,
        session_id=session_id,
        generation_run_id=generation_run_id,
        generation_run_ids=generation_run_ids,
        extra_filter=extra_filter,
    )
    if not by_run:
        if not rows:
            return None
        return combine_usage_summaries(_summary_from_sql_row(row) for row in rows).as_dict()
    grouped: dict[str, list[UsageSummary]] = defaultdict(list)
    for row in rows:
        if row.generation_run_id is not None:
            grouped[row.generation_run_id].append(_summary_from_sql_row(row))
    return {
        run_id: combine_usage_summaries(run_rows).as_dict() for run_id, run_rows in grouped.items()
    }


def usage_summary_dict(summaries: Iterable[UsageSummary | Mapping[str, Any]]) -> dict[str, Any]:
    """The usage payload of combined summaries or summary dictionaries."""

    def as_summary(item: UsageSummary | Mapping[str, Any]) -> UsageSummary:
        if isinstance(item, UsageSummary):
            return item
        return UsageSummary(
            total_cost_usd=item.get("total_cost_usd"),
            event_count=int(item.get("event_count") or 0),
            priced_event_count=int(item.get("priced_event_count") or 0),
            has_unpriced_usage=bool(item.get("has_unpriced_usage")),
            commercial=bool(item.get("commercial")),
            estimated=bool(item.get("estimated")),
            input_tokens=int(item.get("input_tokens") or 0),
            cached_input_tokens=int(item.get("cached_input_tokens") or 0),
            output_tokens=int(item.get("output_tokens") or 0),
            total_tokens=int(item.get("total_tokens") or 0),
            model_ids=list(item.get("model_ids") or []),
            stages=[UsageStage(**stage) for stage in item.get("stages") or []],
        )

    return combine_usage_summaries(as_summary(item) for item in summaries).as_dict()


def workflow_usage_rows(
    session,
    *,
    session_id: str,
    artifact_ids: Collection[str],
    metric_job_ids: Collection[str],
    generation_run_ids: Collection[str],
    agent_run_ids: Collection[str],
    usage_stages: Collection[str],
) -> list[Any]:
    """Aggregate usage for a workflow, grouping non-stage artifacts away."""

    stage_artifact = (
        case((UsageEvent.artifact_id.in_(artifact_ids), UsageEvent.artifact_id), else_=None)
        if artifact_ids
        else literal(None, type_=UsageEvent.artifact_id.type)
    )
    usage_filters = []
    if artifact_ids:
        usage_filters.append(UsageEvent.artifact_id.in_(artifact_ids))
    if metric_job_ids:
        usage_filters.append(UsageEvent.job_id.in_(metric_job_ids))
    if generation_run_ids:
        usage_filters.append(UsageEvent.generation_run_id.in_(generation_run_ids))
    if agent_run_ids:
        usage_filters.append(UsageEvent.agent_run_id.in_(agent_run_ids))
    if usage_stages:
        usage_filters.append(UsageEvent.stage.in_(usage_stages))
    if not usage_filters:
        return []
    return list(
        session.execute(
            select(
                UsageEvent.job_id,
                stage_artifact.label("artifact_id"),
                UsageEvent.generation_run_id,
                UsageEvent.agent_run_id,
                UsageEvent.stage,
                UsageEvent.model_id,
                func.sum(UsageEvent.input_tokens).label("input_tokens"),
                func.sum(UsageEvent.cached_input_tokens).label("cached_input_tokens"),
                func.sum(UsageEvent.output_tokens).label("output_tokens"),
                func.sum(UsageEvent.cost_usd).label("cost_usd"),
                func.count(UsageEvent.cost_usd).label("priced_event_count"),
                func.count(UsageEvent.id).label("event_count"),
                func.max(
                    case(
                        (UsageEvent.raw_usage_json["estimated"].as_boolean().is_(True), 1),
                        else_=0,
                    )
                ).label("estimated"),
                func.max(
                    case(
                        (
                            and_(
                                UsageEvent.raw_usage_json["commercial"].as_boolean().is_(True),
                                UsageEvent.cost_usd.is_(None),
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ).label("has_unpriced_usage"),
                func.max(UsageEvent.created_at).label("created_at"),
            )
            .where(
                UsageEvent.session_id == session_id,
                or_(*usage_filters),
            )
            .group_by(
                UsageEvent.job_id,
                stage_artifact,
                UsageEvent.generation_run_id,
                UsageEvent.agent_run_id,
                UsageEvent.stage,
                UsageEvent.model_id,
            )
        ).all()
    )
