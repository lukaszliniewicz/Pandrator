"""Deterministic inspect-first recommendations."""

from __future__ import annotations

import hashlib
import re
from typing import Any

from ..context import McpRuntime
from ..next_steps import open_stage, plan_project_export, plan_stage
from ..schemas import RecommendNextStepsInput

# "voiceover" names an outcome, not a request to cast or design voices.
_VOICE_CASTING = re.compile(r"\bcast|\bvoices?\b(?![ -]?over)|audio drama|scottish")
_MULTILINGUAL = re.compile(r"multilingual|\blanguages\b|translation project|branches")
_MULTILINGUAL_REASON = (
    "Read 'Several languages from one recording': render any media edit, correct "
    "its media_edit_subtitles, check fillers, then create a translation project "
    "with a branch per language."
)


def _session_translation_project(
    application: Any,
    session: dict[str, Any],
    session_id: str,
) -> bool:
    """Return whether this session is already a project source or branch.

    A recommendation is a hint, so an unknown or unreadable link reads as no
    project rather than breaking the answer.
    """

    membership = session.get("translation_project")
    if isinstance(membership, dict) and membership.get("id"):
        return True
    if "translation_project" in session:
        # The session read already answered: it belongs to no project.
        return False
    reader = getattr(application, "get_translation_project", None)
    if reader is None:
        return False
    try:
        payload = reader(session_id)
    except Exception:
        return False
    project = payload.get("project") if isinstance(payload, dict) else None
    return isinstance(project, dict) and bool(project.get("id"))


# The stages whose subtitles or text a model's run may start from.
_CORRECTION_INPUTS = ("transcribe", "edit_media")
_TRANSLATION_INPUTS = (*_CORRECTION_INPUTS, "correct")
_SUBTITLE_ROLES = frozenset({"transcription", "media_edit_subtitles", "correction"})
_SPEECH_TEXT_INPUTS = (*_TRANSLATION_INPUTS, "translate", "clean_source", "prepare_text")
# What a speech optimisation of each kind of project can start from.
_SPEECH_TEXT_ROLES = {
    "audiobook": frozenset({"prepared_text", "clean_text"}),
    "voiceover": frozenset({"translation", "correction", "transcription"}),
    "media_edit": frozenset({"translation", "correction", "media_edit_subtitles"}),
}


def _named_inputs(workflow: dict[str, Any], keys: tuple[str, ...]) -> list[str]:
    """The files these stages have selected, as the workflow answer names them."""

    stages = {
        str(item.get("key") or item.get("stage_key") or ""): item
        for item in workflow.get("stages") or []
        if isinstance(item, dict)
    }
    named = []
    for key in keys:
        item = stages.get(key) or {}
        artifact = item.get("artifact")
        artifact = artifact if isinstance(artifact, dict) else {}
        if str(artifact.get("state") or "current") != "current":
            continue
        chosen = item.get("selected_artifact_id") or artifact.get("id")
        if chosen:
            named.append(f"{key}={chosen}")
    return named


def _selected_source(
    workflow: dict[str, Any],
    keys: tuple[str, ...],
    roles: frozenset[str] = _SUBTITLE_ROLES,
) -> dict[str, str]:
    """The text these stages lead to, for a run that would choose the newest otherwise."""

    stages = {
        str(item.get("key") or ""): item.get("artifact") or {}
        for item in workflow.get("stages") or []
        if isinstance(item, dict)
    }
    for named in reversed(_named_inputs(workflow, keys)):
        key, _, chosen = named.partition("=")
        artifact = stages.get(key) or {}
        if artifact.get("id") == chosen and artifact.get("role") in roles:
            return {"source_artifact_id": chosen}
    return {}


def _works_on(workflow: dict[str, Any], session: dict[str, Any], keys: tuple[str, ...]) -> str:
    """What a run would start from, so that a new source gives a new run."""

    # Without a named file the session's revision is the best sign of a change.
    named = _named_inputs(workflow, keys) or [f"revision={session.get('revision')}"]
    sources = [
        f"source={item['id']}"
        for item in workflow.get("sources") or []
        if isinstance(item, dict) and item.get("id")
    ]
    return "\n".join([*named, *sources])


def _key(purpose: str, session_id: str, works_on: str = "") -> str:
    safe = re.sub(r"[^A-Za-z0-9._:-]+", "-", session_id)
    key = f"recommend-{purpose}:{safe}"
    if works_on:
        # A short digest: a key may have 200 characters, a session id 80.
        key += f":{hashlib.sha256(works_on.encode()).hexdigest()[:16]}"
    return key


def _import_steps(session: dict[str, Any], session_id: str) -> list[dict[str, Any]]:
    return [
        {
            "tool": "pandrator_browse_local_sources",
            "arguments": {},
            "reason": "The project has no source yet. Find the file in an approved folder.",
        },
        {
            "tool": "pandrator_import_local_source",
            "arguments": {
                "session_id": session_id,
                "expected_session_revision": session.get("revision"),
                "idempotency_key": _key("import", session_id),
            },
            "fill_in": ["root_name", "relative_path"],
            "reason": (
                "Attach the file. For pasted text use pandrator_create_text_source, "
                "for a web address pandrator_import_source_url."
            ),
        },
    ]


def recommend_next_steps(
    runtime: McpRuntime,
    arguments: RecommendNextStepsInput,
) -> dict[str, Any]:
    raw_goal = str(arguments.goal or "").strip()
    goal = raw_goal.casefold()
    if not arguments.session_id and any(
        term in goal
        for term in (
            "collaborat",
            "shared workspace",
            "team workspace",
            "invite user",
            "invite a user",
            "manage users",
            "reset password",
            "multi-user",
            "multiuser",
        )
    ):
        return {
            "schema_version": "1",
            "goal": arguments.goal,
            "basis": "static_guidance",
            "steps": [
                {
                    "tool": "pandrator_explain_system",
                    "arguments": {"topic": "collaboration", "detail": "full"},
                    "reason": "Read Solo opt-in, account roles, workspace approval and complete scope requirements.",
                },
                {
                    "tool": "pandrator_get_target_status",
                    "reason": "Inspect the enrolled target and granted scopes before authorized workspace operations.",
                },
            ],
        }
    multivoice = any(
        term in goal
        for term in (
            "multivoice",
            "multi-voice",
            "multi voice",
            "multiple voices",
            "character voices",
            "audio drama",
        )
    )
    multilingual = bool(_MULTILINGUAL.search(goal))
    voice_steps = []
    if not multivoice and _VOICE_CASTING.search(goal):
        voice_steps = [
            {
                "tool": "pandrator_get_voice_capabilities",
                "reason": "Discover available renderer modes, reference requirements, and markup support.",
            },
            {
                "tool": "pandrator_get_voice_catalog",
                "reason": "Search reusable voices and evidence before designing a new reference.",
            },
            {
                "tool": "pandrator_explain_system",
                "arguments": {"topic": "voice-casting"},
                "reason": "Follow the passive discovery, audition, reference, and casting procedure.",
            },
        ]
    if not arguments.session_id:
        if multivoice and not any(term in goal for term in ("dubbing", "voiceover")):
            return {
                "schema_version": "1",
                "goal": arguments.goal,
                "basis": "static_guidance",
                "steps": [
                    {
                        "tool": "pandrator_explain_system",
                        "arguments": {"topic": "multivoice-audiobooks", "detail": "full"},
                        "reason": "Read the end-to-end procedure once, then create or reuse an audiobook session.",
                    }
                ],
            }
        workflow_topic = (
            "workflows"
            if any(
                word in goal
                for word in (
                    "media edit",
                    "edit video",
                    "edit recording",
                    "cut video",
                    "cut recording",
                    "trim video",
                    "trim recording",
                    "social clip",
                )
            )
            else "voiceover-and-dubbing"
            if any(word in goal for word in ("voiceover", "dub", "dubbing"))
            else "subtitles"
            if any(word in goal for word in ("subtitle", "transcrib", "caption"))
            else "audiobooks"
            if any(word in goal for word in ("book", "epub", "pdf", "audiobook"))
            else "workflows"
        )
        guide_steps: list[dict[str, Any]] = [
            {
                "tool": "pandrator_explain_system",
                "arguments": {"topic": workflow_topic},
                "reason": "Choose the workflow that matches the desired outcome.",
            }
        ]
        if multilingual:
            languages_step = {
                "tool": "pandrator_explain_system",
                "arguments": {"topic": "voiceover-and-dubbing", "detail": "full"},
                "reason": _MULTILINGUAL_REASON,
            }
            if workflow_topic == "voiceover-and-dubbing":
                guide_steps = [languages_step]
            else:
                guide_steps.append(languages_step)
        return {
            "schema_version": "1",
            "goal": arguments.goal,
            "basis": "static_guidance",
            "steps": [
                *voice_steps,
                {
                    "tool": "pandrator_get_target_status",
                    "reason": (
                        "Check authentication scopes and whether local source and "
                        "output roots are configured for the requested workflow."
                    ),
                },
                {
                    "tool": "pandrator_get_system_status",
                    "reason": "Check which local and provider-backed features are available.",
                },
                {
                    "tool": "pandrator_list_sessions",
                    "reason": "Inspect existing work before creating or replacing anything.",
                },
                *guide_steps,
                {
                    "tool": "pandrator_browse_local_sources",
                    "reason": (
                        "If the source is a same-machine file, list only the approved "
                        "root names before selecting a relative path."
                    ),
                },
            ],
        }
    application = runtime.require_application()
    session = application.get_session(arguments.session_id)
    workflow = application.get_workflow(arguments.session_id, summary=True)
    # A session already inside a translation project works in its own branch;
    # only a session outside one needs a project created first.
    in_translation_project = multilingual and _session_translation_project(
        application, session, arguments.session_id
    )
    stages = workflow.get("stages")
    incomplete: list[str] = []
    if isinstance(stages, list):
        for stage in stages:
            if isinstance(stage, dict) and str(stage.get("status") or "") not in {
                "complete",
                "completed",
                "succeeded",
            }:
                key = str(stage.get("key") or stage.get("stage_key") or "")
                if key:
                    incomplete.append(key)
    if multivoice and (session.get("workflow_kind") or session.get("kind")) == "audiobook":
        return {
            "schema_version": "1",
            "goal": arguments.goal,
            "basis": "live_session",
            "session": {
                key: session.get(key)
                for key in ("id", "name", "workflow_kind", "status", "revision")
            },
            "incomplete_stages": incomplete,
            "steps": [
                {
                    "tool": "pandrator_get_voice_setup",
                    "arguments": {"session_id": arguments.session_id},
                    "reason": "Inspect mode, engine, narration budget and revision before atomic multi_voice configuration.",
                },
                {
                    "tool": "pandrator_get_generation_controls",
                    "arguments": {"session_id": arguments.session_id},
                    "reason": "Reuse stable character IDs and current voice bindings; update only the missing cast.",
                },
                {
                    "tool": "pandrator_explain_system",
                    "arguments": {"topic": "multivoice-audiobooks", "detail": "full"},
                    "reason": "Follow prepared JSON annotation, direct compiler preview, reviewed generation, durable waiting and assembly.",
                },
            ],
        }
    steps: list[dict[str, Any]] = [
        *voice_steps,
        {
            "tool": "pandrator_get_workflow",
            "arguments": {"session_id": arguments.session_id},
            "reason": "Review current stages, selections, and prerequisites.",
        },
    ]
    media_edit_session = (session.get("workflow_kind") or session.get("kind")) == "media_edit"
    kind = str(session.get("workflow_kind") or session.get("kind") or "")
    session_id = arguments.session_id
    stage = "" if media_edit_session else open_stage(workflow, kind)
    if stage == "import":
        steps.extend(_import_steps(session, session_id))
    # A model's run is not proposed for a step that is already done.
    offered = (
        set()
        if stage == "import" or media_edit_session
        else {
            key
            for key in ("correct", "translate")
            if key in incomplete
            or not any(item.get("key") == key for item in stages or [] if isinstance(item, dict))
        }
    )
    passive: dict[str, dict[str, Any]] = {}
    if "correct" in offered and ("correct" in goal or "proofread" in goal):
        steps.append(
            {
                "tool": "pandrator_create_dispatch_run",
                "arguments": {
                    "session_id": arguments.session_id,
                    "kind": "correction",
                    **_selected_source(workflow, _CORRECTION_INPUTS),
                    "idempotency_key": _key(
                        "correct", session_id, _works_on(workflow, session, _CORRECTION_INPUTS)
                    ),
                },
                "reason": "Create a passive correction run for this model to process.",
            }
        )
        passive["correct"] = steps[-1]
    if "translate" in offered and "translat" in goal and not multilingual:
        steps.append(
            {
                "tool": "pandrator_create_dispatch_run",
                "arguments": {
                    "session_id": arguments.session_id,
                    "kind": "translation",
                    **_selected_source(workflow, _TRANSLATION_INPUTS),
                    "idempotency_key": _key(
                        "translate", session_id, _works_on(workflow, session, _TRANSLATION_INPUTS)
                    ),
                },
                "reason": "Create a passive translation run after correction is selected.",
            }
        )
        passive["translate"] = steps[-1]
    if (
        not media_edit_session
        and stage != "import"
        and any(word in goal for word in ("speech optim", "tts optim", "speakable"))
    ):
        steps.append(
            {
                "tool": "pandrator_create_speech_optimization_dispatch_run",
                "arguments": {
                    "session_id": session_id,
                    **_selected_source(
                        workflow, _SPEECH_TEXT_INPUTS, _SPEECH_TEXT_ROLES.get(kind, frozenset())
                    ),
                    "idempotency_key": _key(
                        "optimise", session_id, _works_on(workflow, session, _SPEECH_TEXT_INPUTS)
                    ),
                },
                "reason": "Create a passive speech-optimization run for this model.",
            }
        )
    if media_edit_session and raw_goal:
        instructions = raw_goal
        steps.append(
            {
                "tool": "pandrator_plan_media_edit_workflow",
                "arguments": {
                    "session_id": arguments.session_id,
                    "instructions": instructions,
                },
                "reason": (
                    "Plan the complete live media-edit procedure, including source "
                    "setup, caption/ASR timing, passive proposal, review, and render."
                ),
            }
        )
    elif media_edit_session:
        steps.append(
            {
                "tool": "pandrator_get_media_edit",
                "arguments": {"session_id": arguments.session_id},
                "reason": (
                    "Inspect the current edit plan, then supply a nonblank editorial "
                    "goal to plan the complete media-edit procedure."
                ),
            }
        )
    if multilingual and not in_translation_project:
        steps.append(
            {
                "tool": "pandrator_create_translation_project",
                "arguments": {
                    "session_id": session_id,
                    "expected_revision": session.get("revision"),
                    "idempotency_key": _key("languages", session_id),
                },
                "fill_in": ["checkpoint_artifact_id"],
                "reason": (
                    "After any media edit is rendered and its media_edit_subtitles "
                    "are corrected, create one project with a branch per language; "
                    "it returns a work handle to poll with pandrator_get_work."
                ),
            }
        )
    if not media_edit_session and any(word in goal for word in ("tts", "voice", "narrat", "audio")):
        steps.extend(
            [
                {
                    "tool": "pandrator_get_tts_catalog",
                    "reason": "Resolve live service, model, and voice IDs without guessing.",
                },
                {
                    "tool": "pandrator_get_session_settings",
                    "arguments": {
                        "session_id": arguments.session_id,
                        "section": "tts",
                    },
                    "reason": "Get the settings revision before catalog-backed configuration.",
                },
            ]
        )
    # Several languages are generated and exported per branch, not here. A
    # branch or project source plans its own generation and export instead.
    next_step: dict[str, Any] | None = None
    if stage and stage != "import" and (not multilingual or in_translation_project):
        if stage == "export":
            action = plan_project_export(
                session_id, {**workflow, "workflow_kind": kind}, application
            )
        else:
            action = plan_stage(session_id, stage)
        planned = action.model_dump(mode="json", exclude={"needs_your_users_consent"})
        steps.append(planned)
        # A model's run needs subtitles to read; until there are some, plan.
        ready = [
            passive[key]
            for key, inputs in (("correct", _CORRECTION_INPUTS), ("translate", _TRANSLATION_INPUTS))
            if key in passive and _named_inputs(workflow, inputs)
        ]
        next_step = ready[0] if ready else planned
    elif stage == "import":
        next_step = next(step for step in steps if step["tool"] == "pandrator_browse_local_sources")
    return {
        "schema_version": "1",
        "goal": arguments.goal,
        "basis": "live_session",
        "session": {
            "id": session.get("id"),
            "name": session.get("name"),
            "workflow_kind": session.get("workflow_kind"),
            "status": session.get("status"),
            "revision": session.get("revision"),
        },
        "incomplete_stages": incomplete,
        "steps": steps,
        **({"next_action": next_step} if next_step else {}),
    }
