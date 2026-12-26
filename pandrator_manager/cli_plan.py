"""A plan in words, for someone at the command line who has not said yes yet."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .components import builtin_registry
from .sizes import _approximate_size

CONFIRM = "Nothing has been changed. Run the same command with --yes to go ahead."


def _label(component_id: str) -> str:
    try:
        return builtin_registry().definition(component_id).label
    except KeyError:
        return component_id


def _models(plan: Mapping[str, Any]) -> list[str]:
    catalogue = {
        model.id: (model.label.removesuffix(" GGUF"), model.estimated_download_bytes or 0)
        for model in builtin_registry().definition("audio_cpp").models
    }

    def describe(model_id: str) -> str:
        name, size = catalogue.get(model_id, (model_id, 0))
        return f"{name} ({_approximate_size(size)})" if size else name

    lines = []
    for task in plan.get("tasks") or ():
        if task.get("kind") != "stage_audio_cpp":
            continue
        inputs = task.get("inputs") or {}
        changes = inputs.get("model_changes") or {}
        for title, names in (
            ("Models to add", changes.get("add")),
            ("Models to download again", inputs.get("model_refreshes")),
            ("Models to remove", changes.get("remove")),
        ):
            if names:
                lines.append(f"{title}: {', '.join(describe(name) for name in names)}")
    return lines


def _changes(plan: Mapping[str, Any]) -> list[str]:
    tasked = {task.get("component_id") for task in plan.get("tasks") or ()}
    inspections = plan.get("inspections") or {}
    lines = []
    for component_id, desired in (plan.get("desired") or {}).items():
        if component_id not in tasked:
            continue
        state = (inspections.get(component_id) or {}).get("state")
        if not desired.get("present", True):
            verb = "Remove"
        elif state in {"absent", "unknown"}:
            verb = "Install"
        elif state == "degraded" or plan.get("kind") == "repair":
            verb = "Repair"
        else:
            verb = "Update"
        lines.append(f"{verb} {_label(component_id)}")
    release = (plan.get("impacts") or {}).get("release")
    if release and plan.get("tasks"):
        lines.append(f"Install {release.get('product')} {release.get('version')}")
    return lines


def _uninstall(plan: Mapping[str, Any]) -> list[str]:
    impact = (plan.get("impacts") or {}).get("uninstall") or {}
    lines = ["Uninstall Pandrator and Pandrator Manager"]
    if impact.get("export_data"):
        lines.append(f"A copy of your data is saved first to {impact['export_data']}")
    if impact.get("purge_data"):
        # A Manager that is still running may be older and count nothing.
        data = impact.get("user_data") or {}
        projects = data.get("projects")
        what = (
            "all your projects"
            if projects is None
            else f"{projects} project{'' if projects == 1 else 's'}"
        )
        where = f" in {data['path']}" if data.get("path") else ""
        size = ""
        if "bytes" in data:
            least = "at least " if data.get("bytes_at_least") else ""
            size = f" ({least}{_approximate_size(data['bytes']) if data['bytes'] else '0 B'})"
        lines.append(f"Deletes {what} and all recordings{where}{size}. This cannot be undone.")
    else:
        lines.append("Your projects, voices and recordings are kept.")
    return lines


def describe_plan(plan: Mapping[str, Any]) -> str:
    warnings = [f"  {message}" for message in plan.get("warnings") or ()]
    if not plan.get("tasks"):
        return "\n".join(["There is nothing to do.", *warnings])
    uninstall = plan.get("kind") == "uninstall"
    lines = _uninstall(plan) if uninstall else [*_changes(plan), *_models(plan)]
    if plan.get("workspace"):
        lines.append(f"Folder: {Path(plan['workspace']) / 'Pandrator'}")
    if not uninstall:
        if plan.get("estimated_download_bytes"):
            lines.append(
                f"To download: about {_approximate_size(plan['estimated_download_bytes'])}"
            )
        space = []
        if plan.get("estimated_disk_bytes"):
            space.append(f"needs about {_approximate_size(plan['estimated_disk_bytes'])}")
        for check in plan.get("preflight") or ():
            if check.get("code") == "disk.headroom":
                free = (check.get("details") or {}).get("free_bytes")
                if free is not None:
                    space.append(f"{_approximate_size(free) if free else '0 B'} is free")
        if space:
            lines.append(f"Disk space: {', '.join(space)}")
    if warnings:
        lines += ["", "Warnings:", *warnings]
    confirmations = plan.get("confirmations") or ()
    if confirmations:
        lines += ["", "With --yes you also agree to this:"]
        for item in confirmations:
            link = f" {item['url']}" if item.get("url") else ""
            lines.append(f"  {item.get('message')}{link}")
    return "\n".join([*lines, "", CONFIRM])
