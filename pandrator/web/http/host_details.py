"""Answers without the addresses, accounts and folders of the owner's computer.

A guest with a project link, or a member who does not run the installation,
needs to know that a service did not answer and what it is called. Where it
runs, how its key is stored and which file of the program failed are for
whoever looks after the computer.
"""

from __future__ import annotations

import re
from typing import Any

from ..providers.capabilities import without_host_paths

# The answers that repeat what work was started with, where a file lies, or
# what went wrong. Routes that manage connections are not among them.
HOST_DETAIL_ENDPOINTS = frozenset(
    {
        "agent_run_accept",
        "agent_run_create",
        "agent_run_list",
        "agent_run_resume",
        "agent_step_list",
        "create_source_cleaning_dispatch_run",
        "event_snapshot",
        "generation_admission_create",
        "generation_operation_get",
        "generation_recast_start",
        "generation_run_cancel",
        "generation_run_coverage_get",
        "generation_run_detail",
        "generation_run_list",
        "generation_run_pause",
        "generation_run_preview",
        "generation_run_repair_timing",
        "generation_run_resume",
        "generation_run_start",
        "generation_summary",
        "get_source_cleaning_dispatch_run",
        "job_cancel",
        "job_get",
        "job_list",
        "job_logs",
        "job_video_tail_decision",
        "list_source_cleaning_dispatch_runs",
        "output_assembly_create",
        "output_assembly_latest",
        "output_mix_preview",
        "project_operation_cancel",
        "project_operation_execute",
        "project_operation_get",
        "project_operation_preview",
        "project_operation_retry_preview",
        "session_source_attach",
        "session_source_list",
        "source_reuse",
        "subtitle_evidence_create",
        "subtitle_evidence_get",
        "subtitle_evidence_list",
        "work_cancel",
        "work_events",
        "work_get",
        "work_list",
        "workflow_get",
        "workflow_plan_create",
        "workflow_plan_execute",
        "workflow_plan_get",
        "workflow_run_stage",
    }
)
_ACCOUNT_KEYS = frozenset(
    {"secret_ref", "credential_ref", "api_key_env", "api_base", "base_url", "trace", "traceback"}
)
_ACCOUNT_SUFFIXES = (
    "_secret_ref",
    "_credential_ref",
    "_api_key_env",
    "_api_base",
    "_base_url",
    "_server_url",
)
# Every connection of the workspace, whether this work uses it or not.
_CATALOGUE_KEYS = frozenset({"provider_configs", "service_configs", "openai_audio_endpoints_json"})
_MESSAGE_KEYS = frozenset(
    {"detail", "error", "error_message", "last_error", "message", "progress_detail"}
)
# What people wrote or said may hold a stroke and is no folder: texts and names,
# what a model or voice is told (prompts, instructions, directions, glossaries),
# and what they describe or ask. A page sends much of it back as it was read.
_WORDS_KEY = re.compile(
    r"(?:^|_)(?:text|xml|transcript|title|label|notes?|name"
    r"|prompts?|instructions?|directions?|descriptions?|glossary|context"
    r"|goal|question|lyrics|hotwords)$"
)
# Tables from one of a person's words to another, by the name of the table.
_WORD_TABLE_KEY = re.compile(r"(?:^|_)glossary$")
_ADDRESS = re.compile(
    r"""https?://[^\s'"<>)]+                              # an address
      | \bhost='[^']*',\s*port=\d+                        # as urllib3 writes it
      | (?<=resolve\ )'[^']+'
      | \[[0-9a-fA-F:]*:[0-9a-fA-F:]*\](?::\d+)?          # IPv6
      | \b\d{1,3}(?:\.\d{1,3}){3}\b(?::\d+)?              # IPv4
      | \b[A-Za-z][\w-]*(?:\.[\w-]+)*:\d{2,5}\b           # a name with a port
    """,
    re.VERBOSE,
)


def without_host_details(value: Any) -> Any:
    """The same answer, its fields kept, without what only the computer's owner needs."""
    if isinstance(value, list):
        return [without_host_details(item) for item in value]
    if isinstance(value, dict):
        return {key: _field(str(key).casefold(), item) for key, item in value.items()}
    if isinstance(value, str) and value.startswith("/api/"):
        return value
    return without_host_paths(value)


def _sentence(message: str) -> str:
    """What went wrong, without the lines of the program it went through."""
    said, trace, lines = message.partition("Traceback (most recent call last):")
    if not trace:
        return message
    return said.rstrip() or lines.rstrip().rpartition("\n")[2]


def _field(name: str, value: Any) -> Any:
    if name in _ACCOUNT_KEYS or name.endswith(_ACCOUNT_SUFFIXES):
        return None
    if name in _CATALOGUE_KEYS and value:
        return type(value)()
    if isinstance(value, dict) and _WORD_TABLE_KEY.search(name):
        # Its keys are a person's words too, so no name in it says what it holds.
        return {
            key: item if isinstance(item, str) else without_host_details(item)
            for key, item in value.items()
        }
    if isinstance(value, list) and _WORDS_KEY.search(name):
        return [item if isinstance(item, str) else without_host_details(item) for item in value]
    if isinstance(value, str):
        if _WORDS_KEY.search(name):
            return value
        if name in _MESSAGE_KEYS:
            value = _ADDRESS.sub("…", _sentence(value))
    return without_host_details(value)


__all__ = ["HOST_DETAIL_ENDPOINTS", "without_host_details"]
