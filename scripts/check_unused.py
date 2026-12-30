"""Report code that nothing in the product uses.

Functions, methods and classes that only a test calls are reported too: that is
how whole modules stayed behind after what they were for had gone. A name that
occurs in a string counts as used, because jobs and tasks are found by name.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

from vulture import Vulture

ROOT = Path(__file__).resolve().parent.parent
PACKAGES = ("pandrator", "pandrator_manager", "pandrator_mcp", "scripts")
KINDS = {"function", "method", "class"}

# What these mark is called by the library that provides them.
DECORATORS = [
    "@app.*",
    "@api.*",
    "@server.*",
    "@event.listens_for",
    "@field_validator",
    "@model_validator",
    "@model_serializer",
    "@scenario",
    "@dbus_property",
    "@method",
    "@signal",
]

NAMES = ["do_*", "handle_*tag", "log_message"]  # of http.server and html.parser

# "file:name" and the reason it stays. When this no longer fits on a page, the
# check has stopped being worth its trouble.
ALLOWED = {
    "pandrator_manager/__init__.py:__getattr__": "Python calls it",
    "pandrator_mcp/native_enums.py:__class_getitem__": "Python calls it",
    "pandrator_mcp/transport.py:_new_conn": "urllib3 calls it",
    "pandrator_mcp/argument_validation.py:intercept_tool_call": "the MCP library calls it",
    "pandrator/web/db/models.py:StageRun": "a table of every library; needs a migration to go",
    "pandrator/web/db/models.py:CapabilitySnapshot": "a table of every library; needs a migration to go",
    # Tests set up and read a state through these.
    "pandrator/logic/tts_service_catalogue.py:clear_service_catalogue_memo": "between tests",
    "pandrator/runtime/startup_status.py:_reset": "between tests",
    "pandrator/web/generation/generation_history_reads.py:latest_run": "compared with the summary",
    "pandrator/web/jobs/jobs.py:events_for": "what a job recorded",
    "pandrator/web/sources/source_library.py:ensure_for_artifact": "one step of a request",
    "pandrator/web/generation/workspace.py:update_segment": "one step of a request",
    "pandrator/web/generation/workspace.py:update_segments": "one step of a request",
    "pandrator/web/generation/workspace.py:request_timing_repair": "one step of a request",
    "pandrator_manager/state/store.py:events_after": "what the Manager recorded",
    "pandrator_manager/state/store.py:event_bounds": "what the Manager recorded",
}


def _names_in_strings(source: str) -> set[str]:
    return {
        node.value
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.isidentifier()
    }


def unused(root: Path = ROOT, allowed: dict[str, str] | None = None) -> list[str]:
    allowed = ALLOWED if allowed is None else allowed
    finder = Vulture(ignore_names=NAMES, ignore_decorators=DECORATORS)
    packages = [root / name for name in PACKAGES if (root / name).is_dir()]
    sources = [
        path
        for package in packages
        for path in sorted(package.rglob("*.py"))
        if not {"build", "dist"} & set(path.relative_to(package).parts)
    ]
    finder.scavenge(sources)
    in_strings: set[str] = set()
    for path in sources:
        in_strings |= _names_in_strings(path.read_text(encoding="utf-8"))

    def called_by_name(name: str) -> bool:
        # The Manager finds a task's methods by the kind of the task.
        for prefix in ("_execute_", "_rollback_"):
            if name.startswith(prefix):
                return name.removeprefix(prefix) in in_strings
        return name in in_strings

    found, excused = [], set()
    for item in finder.get_unused_code(min_confidence=60):
        path = Path(item.filename).relative_to(root).as_posix()
        if item.confidence < 100:
            if item.typ not in KINDS or called_by_name(item.name):
                continue
            if "/migrations/versions/" in path and item.name == "downgrade":
                continue
        if f"{path}:{item.name}" in allowed:
            excused.add(f"{path}:{item.name}")
            continue
        found.append(f"{path}:{item.first_lineno}: {item.message}")
    found += [
        f"{name}: is used or gone; take it off the list in scripts/check_unused.py"
        for name in sorted(allowed.keys() - excused)
    ]
    return found


if __name__ == "__main__":
    findings = unused()
    print("\n".join(findings) or "Everything is used.")
    sys.exit(bool(findings))
