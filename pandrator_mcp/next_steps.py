"""The next call after a kind of work, in one place.

=====================================  ==================================
What an answer shows                   Next call
=====================================  ==================================
work that is queued or running         get_work, waiting, without events
a generation operation still running   get_generation_operation, waiting
speech made for every block            plan_workflow, export of its run
an export or assembled file            download_artifact
another finished job of a project      recommend_next_steps
a finished model (passive) run         recommend_next_steps
a run whose result was not written      claim once more, which writes it
a transcription still running          transcription_get, waiting
a finished transcription               transcription_result
a new or changed voice                 get_voice_catalog for that voice
a prepared speech plan                 the doubtful blocks (view=review)
edited blocks                          those blocks, and voicing just them
a failed job                           get_work, with its events
=====================================  ==================================
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from typing import Any

from .errors import NextAction, PandratorMcpError
from .settings import DEFAULT_MAXIMUM_WAIT_SECONDS

# Jobs whose speech is what an export is then made from.
_SPEECH_KINDS = ("generation.run", "generation.repair-existing", "workflow.continue")
_VOICE_KINDS = ("voice.",)


def follow_work(
    work_id: str,
    *,
    work_type: str = "job",
    wait_seconds: int = 0,
    reason: str = "Wait for this work to end.",
) -> NextAction:
    """Wait on work; never without a wait, and without the events so far."""

    return NextAction(
        tool="pandrator_get_work",
        arguments={
            "work_id": work_id,
            "work_type": work_type,
            "wait_seconds": wait_seconds if wait_seconds > 0 else DEFAULT_MAXIMUM_WAIT_SECONDS,
        },
        reason=reason,
    )


def follow_generation_operation(
    operation_id: str,
    *,
    wait_seconds: int = 0,
    include_coverage: bool = True,
) -> NextAction:
    return NextAction(
        tool="pandrator_get_generation_operation",
        arguments={
            "operation_id": operation_id,
            "wait_seconds": wait_seconds if wait_seconds > 0 else DEFAULT_MAXIMUM_WAIT_SECONDS,
            "include_coverage": include_coverage,
        },
        reason="Wait for preparation and synthesis, then read the audio coverage.",
    )


def export_plan(
    session_id: str,
    generation_run_id: str,
    *,
    audio_version_side: str | None = None,
    reason: str = "The speech is ready; plan the export of this run.",
) -> NextAction:
    arguments = {
        "session_id": session_id,
        "target_stage": "export",
        "generation_run_id": generation_run_id,
    }
    if audio_version_side:
        arguments["audio_version_side"] = audio_version_side
    return NextAction(tool="pandrator_plan_workflow", arguments=arguments, reason=reason)


def download(artifact_id: str, *, reason: str = "Download the finished file.") -> NextAction:
    return NextAction(
        tool="pandrator_download_artifact",
        arguments={"artifact_id": artifact_id},
        reason=f"{reason} It is there when state is completed; otherwise call again.",
    )


def what_is_next(
    session_id: str, *, reason: str = "See which step of the project is open now."
) -> NextAction:
    return NextAction(
        tool="pandrator_recommend_next_steps",
        arguments={"session_id": session_id},
        reason=reason,
    )


def voice_in_catalog(voice_id: str | None, workspace_id: str | None, *, reason: str) -> NextAction:
    arguments: dict[str, Any] = {}
    if voice_id:
        arguments.update({"query": voice_id, "kind": "managed"})
    if workspace_id:
        arguments["workspace_id"] = workspace_id
    return NextAction(tool="pandrator_get_voice_catalog", arguments=arguments, reason=reason)


def speech_plan_review(session_id: str, plan_revision_id: str | None) -> NextAction:
    arguments: dict[str, Any] = {
        "session_id": session_id,
        "view": "review",
        "doubtful_only": True,
    }
    if plan_revision_id:
        arguments["plan_revision_id"] = plan_revision_id
    return NextAction(
        tool="pandrator_list_generation_segments",
        arguments=arguments,
        reason="Read the blocks in doubt before generating; view=review without "
        "doubtful_only shows them all.",
    )


def after_an_edit(session_id: str, blocks: list[Any]) -> list[NextAction]:
    """The edited blocks alone, not the whole book, and their speech if it no longer fits."""
    edited = [block for block in blocks if isinstance(block, dict) and block.get("id")]
    if not edited:
        return []
    actions = [
        NextAction(
            tool="pandrator_list_generation_segments",
            arguments={"session_id": session_id, "segment_ids": [block["id"] for block in edited]},
            reason="See the edited blocks and their recordings.",
        )
    ]
    unfit = [
        block for block in edited if block.get("status") == "stale" and not block.get("removed")
    ]
    if unfit:
        ids = [block["id"] for block in unfit]
        state = "\0".join(f"{block['id']}:{block.get('revision')}" for block in unfit)
        actions.append(
            NextAction(
                tool="pandrator_regenerate_segments",
                arguments={
                    "session_id": session_id,
                    "segment_ids": ids,
                    "idempotency_key": "voice-edits:"
                    + hashlib.sha256(state.encode()).hexdigest()[:32],
                },
                reason="Voice exactly these blocks again if the text has been voiced already. "
                "This makes speech, which costs money with a paid provider.",
            )
        )
    return actions


#: For the first claim of a run that several workers share.
A_KEY_FOR_EACH_WORKER = (
    "Each worker needs an idempotency_key of its own: the same key gets the same batch."
)
#: Never among the arguments: whoever lost the instructions would work without them.
IF_THE_MANIFEST_IS_KNOWN = (
    "Add known_manifest_hash with the manifest_hash of the last claim if you still have its "
    "manifest; leave it out once your conversation was shortened."
)


def after_claim(idempotency_key: str) -> str:
    """A short name for what follows this claim; the key itself would grow with every step."""

    return hashlib.sha256(idempotency_key.encode()).hexdigest()[:12]


def after_an_old_claim(
    payload: dict[str, Any], claim: Callable[[str], NextAction], look: NextAction
) -> NextAction:
    """A claim key whose batch is accepted already gives it back: nothing is left to submit."""

    state = str(payload.get("run_status") or "")
    if state == "finalizing":
        return finish_run(claim("finish"))
    if state in {"ready", "running"}:
        return claim(str(payload.get("batch_id") or "next"))
    return look


def finish_run(claim: NextAction) -> NextAction:
    """Every batch is accepted, but the disk was full or the database busy: a claim finishes it."""

    return claim.model_copy(
        update={
            "reason": "Every batch is accepted, only the result could not be written yet. "
            "This call writes it and answers with the receipt."
        }
    )


def submit_batch(tool: str, claim: dict[str, Any], what: str, **more: Any) -> list[NextAction]:
    """What follows a claimed batch. The work itself is the assistant's to add."""

    batch_id, lease_token = claim.get("batch_id"), claim.get("lease_token")
    if not batch_id or not lease_token:
        return []
    # A batch that comes back has another lease, so its answer needs another key.
    key = hashlib.sha256(f"{batch_id}:{lease_token}".encode()).hexdigest()[:32]
    return [
        NextAction(
            tool=tool,
            arguments={
                **more,
                "batch_id": batch_id,
                "lease_token": lease_token,
                "idempotency_key": f"submit:{key}",
            },
            reason=f"Do the task yourself, then submit it with {what}.",
        )
    ]


def transcription(
    transcription_id: str, status: str, *, wait_seconds: int = 0, format: str = ""
) -> list[NextAction]:
    if status == "succeeded":
        # Without it the result comes as plain text, whatever was chosen.
        chosen = {"format": format} if format in {"txt", "srt", "json"} else {}
        return [
            NextAction(
                tool="pandrator_transcription_result",
                arguments={"id": transcription_id, **chosen},
                reason="Read the finished transcript.",
            )
        ]
    if status in {"failed", "canceled", "interrupted", ""}:
        return []
    return [
        NextAction(
            tool="pandrator_transcription_get",
            arguments={
                "id": transcription_id,
                # This route waits half a minute at most.
                "wait_seconds": min(wait_seconds or DEFAULT_MAXIMUM_WAIT_SECONDS, 30),
            },
            reason="Wait for the transcription to end.",
        )
    ]


def _artifact_ids(summary: dict[str, Any]) -> list[str]:
    many = summary.get("artifact_ids")
    found = many if isinstance(many, list) else []
    found = [
        *found,
        *(
            summary.get(key)
            for key in ("artifact_id", "output_artifact_id", "manifest_artifact_id")
        ),
    ]
    return list(dict.fromkeys(item for item in found if isinstance(item, str) and item))


def after_work(work: dict[str, Any], state: str) -> list[NextAction]:
    """What follows a job that has ended; ``work`` is the application's view of it."""

    work_id = str(work.get("id") or work.get("work_id") or "")
    kind = str(work.get("kind") or "")
    session_id = str(work.get("session_id") or "")
    summary = work.get("result_summary")
    summary = summary if isinstance(summary, dict) else {}
    if state == "failed":
        return [
            NextAction(
                tool="pandrator_get_work",
                arguments={"work_id": work_id, "include_events": True},
                reason="Read what failed; its message says what to mend before trying again.",
            )
        ]
    if state != "succeeded":
        return []
    if kind == "maintenance.session_purge_preview":
        return [
            NextAction(
                tool="pandrator_get_session_purge_inspection",
                arguments={"job_id": work_id},
                reason="Read the stored impact and guard before admitting permanent deletion.",
            )
        ]
    if kind == "workflow.continue":
        # Its summary lists what each stage made; the last one is what was asked.
        made = [item for item in summary.get("artifacts") or [] if isinstance(item, dict)]
        last = made[-1] if made else {}
        if session_id and summary.get("target_stage") not in {"export", "generate_audio"}:
            return [what_is_next(session_id)]
        summary = last
    files = _artifact_ids(summary)
    run_id = str(summary.get("generation_run_id") or "")
    if kind in _SPEECH_KINDS and run_id:
        finished = str(summary.get("status") or "completed") == "completed"
        if not session_id:
            return []
        return [export_plan(session_id, run_id) if finished else what_is_next(session_id)]
    if (
        kind.startswith(("export.", "generation.assemble", "outputs.refresh", "workflow."))
        and files
    ):
        return [download(item) for item in files[:3]]
    if kind.startswith(_VOICE_KINDS):
        voice_id = summary.get("voice_id")
        workspace_id = summary.get("workspace_id")
        return [
            voice_in_catalog(
                voice_id if isinstance(voice_id, str) else None,
                workspace_id if isinstance(workspace_id, str) else None,
                reason="Read the voice as it is now.",
            )
        ]
    if kind == "speech.prepare" and session_id:
        revision = summary.get("revision_id") or summary.get("plan_revision_id")
        return [speech_plan_review(session_id, revision if isinstance(revision, str) else None)]
    if kind == "speech.performance" and session_id and isinstance(summary.get("plan_id"), str):
        return [
            NextAction(
                tool="pandrator_get_performance_plan",
                arguments={
                    "session_id": session_id,
                    "plan_id": summary["plan_id"],
                    "view": "annotations",
                    "include_units": True,
                    "limit": 25,
                },
                reason="Inspect the analysed annotations before adopting them.",
            )
        ]
    # A project copy, a generation admission and the like have their own answers.
    if session_id and kind.startswith(("dubbing.", "source.", "text.")):
        return [what_is_next(session_id)]
    return []


_DONE = frozenset({"complete", "completed", "succeeded"})
# Projects whose speech is made before anything can be exported.
_SPOKEN_KINDS = frozenset({"audiobook", "voiceover"})
_SUBTITLE_STAGES = ("transcribe", "correct", "translate")


def open_stage(workflow: dict[str, Any], workflow_kind: str | None = None) -> str:
    """The step a project is at: ``import``, a stage to run, or ``export``.

    Read from the kind of project and the stages that are done, never from the
    words of a goal.
    """

    stages = _stages(workflow)
    if workflow.get("sources") == [] and not any(
        item.get("artifact") or item.get("artifacts") for item in stages.values()
    ):
        return "import"
    kind = str(workflow_kind or workflow.get("workflow_kind") or "")

    def open_(key: str) -> bool:
        item = stages.get(key)
        return item is not None and str(item.get("status") or "") not in _DONE

    if kind in _SPOKEN_KINDS:
        return "generate_audio" if open_("generate_audio") else "export"
    for key in _SUBTITLE_STAGES:
        item = stages.get(key) or {}
        asked = item.get("included", True) or item.get("required")
        if open_(key) and asked and item.get("executable", True):
            return key
    return "export"


def plan_stage(session_id: str, stage: str) -> NextAction:
    return NextAction(
        tool="pandrator_plan_workflow",
        arguments={"session_id": session_id, "target_stage": stage},
        reason=f"Plan the open step ({stage}) and read what it sends where before executing.",
    )


def _stages(workflow: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        str(item.get("key") or item.get("stage_key") or ""): item
        for item in workflow.get("stages") or []
        if isinstance(item, dict)
    }


def chose_subtitles(application: Any, session_id: str) -> bool:
    """Whether the person has set which subtitles an export takes, here or for all projects."""

    try:
        settings = application.get_session_settings(session_id, "output")
    except PandratorMcpError:
        return False
    saved = [settings.get(layer) for layer in ("override", "global")]
    return any(isinstance(layer, dict) and "subtitle_selection" in layer for layer in saved)


def plan_project_export(
    session_id: str, workflow: dict[str, Any], application: Any = None
) -> NextAction:
    """An export of a whole project; narration takes the recordings chosen now."""

    workflow_kind = str(workflow.get("workflow_kind") or "")

    arguments: dict[str, Any] = {
        "session_id": session_id,
        "target_stage": "export",
        "continuation": False,
    }
    if workflow_kind == "subtitles":
        arguments["export_mode"] = "subtitles"
        # Without a choice of the person's, an export would bring the source as well.
        translated = str(_stages(workflow).get("translate", {}).get("status") or "") in _DONE
        if translated and not (application and chose_subtitles(application, session_id)):
            arguments["subtitle_selection"] = "translation"
    elif workflow_kind in _SPOKEN_KINDS:
        arguments["current_recordings"] = True
        if workflow_kind == "audiobook":
            arguments["export_mode"] = "audio"
    return NextAction(
        tool="pandrator_plan_workflow",
        arguments=arguments,
        reason="Everything the export needs is there; plan the file to deliver.",
    )


def missing_input(
    error: PandratorMcpError,
    application: Any,
    session_id: str,
    target: str,
    *,
    current_recordings: bool = False,
) -> PandratorMcpError:
    """A refused plan that says what is missing and which call supplies it."""

    if "missing a required input" not in str(error):
        return error
    try:
        workflow = application.get_workflow(session_id, summary=True)
        stage = open_stage(workflow)
    except PandratorMcpError:
        return error
    stages = _stages(workflow)
    if stage != "import" and target in stages:
        # What a stage reads is made by one before it, not by the step a project is at.
        before = list(stages)[: list(stages).index(target)]
        unfinished = [
            key
            for key in before
            if str(stages[key].get("status") or "") not in _DONE
            and stages[key].get("included", True)
            and stages[key].get("executable", True)
        ]
        if unfinished:
            stage = unfinished[0]
    if stage == "import":
        advice = "Import a source into the project first."
        actions = [
            NextAction(
                tool="pandrator_browse_local_sources",
                arguments={},
                reason="Find the file to import, or create a text source.",
            )
        ]
    elif stage == target == "export" and not current_recordings:
        advice = "Name the finished run, or export the recordings chosen now."
        actions = [plan_project_export(session_id, workflow, application)]
    elif stage in {target, "export"}:
        advice = "Name the finished run, or ask which step is open."
        actions = [what_is_next(session_id)]
    else:
        advice = f"The stage {stage} has to be finished first."
        actions = [plan_stage(session_id, stage)]
    error.args = (f"{error} {advice}",)
    error.next_actions = actions
    return error
