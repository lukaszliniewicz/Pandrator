"""Canonical execution action for immutable workflow-plan receipts."""

from __future__ import annotations

from typing import Any

from .errors import NextAction, UserConsentRequirement
from .results import ToolOutcome
from .schemas.common import WarningMessage


def _confirmation_sentence(code: str, plan: dict[str, Any]) -> UserConsentRequirement:
    """Say what a confirmation would send where or why the cost is unknown."""
    if code == "external_provider":
        services: list[str] = []
        for item in plan.get("external_services") or []:
            if not isinstance(item, dict):
                continue
            provider = str(item.get("provider") or "external provider")
            if provider == "unresolved":
                services.append("a language model that has not been chosen yet")
                continue
            model = str(item.get("model") or "").strip()
            base_url = str(item.get("base_url") or "").strip()
            parts = [provider]
            if model:
                parts.append(model)
            if base_url:
                parts.append(base_url)
            services.append(" / ".join(parts))
        where = "; ".join(services[:8]) or "an external provider"
        sent = (
            ", ".join(
                str(value).replace("_", " ")
                for value in (plan.get("data_categories") or [])[:8]
                if str(value).strip()
            )
            or "text or audio"
        )
        return UserConsentRequirement(
            code=code,
            message=f"It sends {sent} to {where}.",
        )
    if code == "estimated_cost_unknown":
        return UserConsentRequirement(
            code=code,
            message="The provider cost is unknown until the run finishes.",
        )
    return UserConsentRequirement(
        code=code,
        message=f"This plan also needs the person to confirm {code}.",
    )


def _plan_summary(plan: dict[str, Any]) -> dict[str, Any]:
    """Drop the bulky resolved settings snapshot; keep the plan digest intact.

    Execution is decided by the stored plan and the digest, so the receipt may be
    smaller without changing what ``pandrator_execute_workflow_plan`` accepts.
    """

    result = dict(plan)
    settings = plan.get("settings")
    omitted: list[str] = []
    if isinstance(settings, dict):
        kept = {key: value for key, value in settings.items() if key != "resolved_snapshot"}
        if "resolved_snapshot" in settings:
            omitted.append("settings.resolved_snapshot")
        result["settings"] = kept
    result["view"] = "summary"
    result["omitted"] = omitted
    return result


def workflow_plan_outcome(plan: dict[str, Any], *, view: str = "summary") -> ToolOutcome:
    result = plan if view == "full" else _plan_summary(plan)
    plan_id = str(plan.get("plan_id") or "")
    open_confirmations = [
        str(value).strip()
        for value in (plan.get("required_confirmations") or [])
        if str(value).strip()
    ]
    consent = [_confirmation_sentence(code, plan) for code in open_confirmations]
    reason = (
        "Ask the person to approve each open confirmation before executing the "
        "exact unexpired plan; only then pass their values in accepted_confirmations."
        if consent
        else "Execute the exact unexpired plan after reviewing its stages and disclosures."
    )
    return ToolOutcome(
        result=result,
        warnings=[
            WarningMessage(code="prerequisite_rerun", message=str(value))
            for value in (plan.get("warnings") or [])
            if str(value).strip()
        ],
        next_actions=[
            NextAction(
                tool="pandrator_execute_workflow_plan",
                arguments={
                    "plan_id": plan_id,
                    "plan_digest": str(plan.get("plan_digest") or ""),
                    "accepted_confirmations": [],
                    "idempotency_key": f"workflow-plan:{plan_id}",
                },
                reason=reason,
                needs_your_users_consent=consent,
            )
        ]
        if plan_id and plan.get("plan_digest")
        else [],
    )
