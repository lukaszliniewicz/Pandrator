"""Resumable per-segment generation with explicit dependencies."""

from __future__ import annotations

import threading
from contextlib import ExitStack
from typing import Any

from sqlalchemy.orm import Session

from pandrator.logic import sentence_segmenter
from pandrator.logic.dubbing.passage_regroup import selection_is_partial

from ..access.generation_execution_policy import (
    GenerationExecutionProof,
    generation_child_scope,
    require_generation_execution,
)
from ..cast.speech_input_contracts import SpeechInputOwner
from ..jobs.generation_progress import JobProgressState, open_job_progress_state
from ..jobs.resource_keys import uses_local_service
from ..jobs.workflow_generation_protocols import Progress
from .generation_run_inputs import (
    ChangeSettings,
    GenerationExecutionContext,
    Prove,
    RunInputs,
    make_spoken_forms,
    prepare_voice_conversion,
    read_run_inputs,
    read_speech_settings,
)
from .segment_renderer import SegmentRenderer, stop_asked_before_request
from .workflow_generation_finalization import (
    finalize_generation_run,
    restore_optional_pass_status,
)


def run_generation(
    context: GenerationExecutionContext,
    payload: dict[str, Any],
    progress: Progress,
    cancel_event: threading.Event,
) -> dict[str, Any]:
    """Keep current generation authority across speech transport and publication."""
    from pandrator.logic.tts_io_policy import tts_io_scope

    with context.database.snapshot_session() as session:
        captured = require_generation_execution(session, payload)

    def prove_root(current: Session | None = None) -> GenerationExecutionProof:
        if current is not None:
            return require_generation_execution(current, payload, expected=captured)
        with context.database.snapshot_session() as session:
            return prove_root(session)

    from ..cast.generation_speech_inputs import GenerationSpeechInputs
    from .generation_runtime_speech import GenerationSpeechRuntime

    with ExitStack() as stack:
        secrets: set[str] = set()

        def remember_secret(value: str) -> None:
            if value and value not in secrets and context.secret_redactor is not None:
                stack.enter_context(context.secret_redactor.scoped_values((value,)))
                secrets.add(value)

        speech = GenerationSpeechRuntime(
            context.database,
            context.paths,
            context.tts_providers,
            context.manager_bridge,
            captured,
            prove_root,
            context._hydrate_tts_settings,
            remember_secret,
        )
        stack.callback(speech.close)

        def prove(current: Session | None = None) -> GenerationExecutionProof:
            if current is None:
                with context.database.snapshot_session() as session:
                    return prove(session)
            proof = prove_root(current)
            speech.check(current)
            inputs.check(current)
            return proof

        def before_io() -> None:
            if stop_asked_before_request(cancel_event):
                raise ValueError("Audio generation was cancelled before its next request.")
            prove()

        inputs = GenerationSpeechInputs(
            context.database,
            context.paths,
            SpeechInputOwner(captured.workspace_id, captured.project_id, captured.session_id),
            before_io,
        )

        def prepare_reference(settings: dict[str, Any]) -> dict[str, Any]:
            def legacy_prepare(value: dict[str, Any]) -> dict[str, Any]:
                from pandrator.logic.speech_performance import resolve_capabilities

                from ..access.contracts import AccessDenied, WorkspaceNotFound
                from ..access.voice_policy import require_current_voice_library_read
                from ..cast.speech_inputs import speech_input_adapter

                if (
                    speech_input_adapter(value)[0] == "audio_cpp"
                    and "audio_cpp_voice_ref" not in value
                ):
                    before_io()
                    try:
                        with context.database.snapshot_session() as current:
                            require_current_voice_library_read(current, captured.workspace_id)
                    except (AccessDenied, WorkspaceNotFound):
                        if resolve_capabilities(value).get("voice_mode") in {"prebuilt", "design"}:
                            # The model speaks with voices of its own; none is in the library.
                            return value
                        voice = str(value.get("voice") or value.get("speaker") or "").strip()
                        raise ValueError(
                            f"The project has no copy of the voice “{voice}”, and the voice library"
                            " belongs to its owner. Ask the owner to choose the voice for this"
                            " project once more; the project then keeps a copy."
                        ) from None
                return context.prepare_audio_cpp_voice_reference(
                    value, workspace_id=captured.workspace_id
                )

            return inputs.prepare(settings, legacy_prepare=legacy_prepare)

        with tts_io_scope(
            before_io,
            allow_environment_credentials=captured.host_credentials_allowed,
            allow_host_adc=captured.host_credentials_allowed,
            redact_diagnostic=context.secret_redactor.redact if context.secret_redactor else None,
        ):
            try:
                with open_job_progress_state(
                    str(payload.get("_job_id") or "") or None
                ) as progress_state:
                    return _run_generation(
                        context,
                        payload,
                        progress,
                        cancel_event,
                        prove=prove,
                        hydrate=speech.hydrate,
                        validate=speech.validate,
                        prepare_reference=prepare_reference,
                        progress_state=progress_state,
                    )
            except Exception as error:
                if context.secret_redactor is None:
                    raise
                from pandrator.logic.tts_io_policy import TtsIoDenied

                from ..access.contracts import AccessDenied

                if isinstance(error, (AccessDenied, TtsIoDenied)):
                    raise
                visible: BaseException | None = error
                seen: set[int] = set()
                needs_redaction = False
                while visible is not None and id(visible) not in seen:
                    seen.add(id(visible))
                    if context.secret_redactor.redact(visible) != str(visible):
                        needs_redaction = True
                        break
                    visible = visible.__cause__ or (
                        None if visible.__suppress_context__ else visible.__context__
                    )
                if not needs_redaction:
                    raise
                from ..providers.tts_provider_contracts import TtsProviderError

                message = context.secret_redactor.redact(error)
                if isinstance(error, TtsProviderError):
                    raise TtsProviderError(
                        error.service_id, error.operation, message, retryable=error.retryable
                    ) from None
                raise RuntimeError(message) from None


def _run_generation(
    context: GenerationExecutionContext,
    payload: dict[str, Any],
    progress: Progress,
    cancel_event: threading.Event,
    *,
    prove: Prove,
    hydrate: ChangeSettings,
    validate: ChangeSettings,
    prepare_reference: ChangeSettings,
    progress_state: JobProgressState | None = None,
) -> dict[str, Any]:
    """Generate immutable per-segment takes with safe pause and resume boundaries."""

    inputs = read_run_inputs(context, payload, progress, prove)
    # At most one optional second pass may run: early cue-boundary repair takes
    # precedence when enabled, otherwise passage regrouping may run. Child runs
    # carry a parent marker so neither pass can recursively run.
    second_pass = (
        None
        if inputs.is_audio_version
        else context._voiceover_second_pass(
            inputs.snapshot,
            operation=inputs.operation,
            has_selected_ids=selection_is_partial(inputs.snapshot, inputs.selected_ids),
            workflow_kind=inputs.workflow_kind,
        )
    )

    def recording_progress(value: float, detail: str | None = None) -> None:
        progress(value if second_pass is None else 0.85 * value, detail)

    recording_progress(0.0, "Loading speech provider settings")
    speech = read_speech_settings(context, inputs, hydrate=hydrate, validate=validate, prove=prove)
    forms = make_spoken_forms(context, inputs, speech, recording_progress, cancel_event)
    inputs, conversion = prepare_voice_conversion(context, inputs)
    renderer = SegmentRenderer(
        context,
        inputs,
        speech,
        forms,
        conversion,
        progress=recording_progress,
        progress_state=progress_state,
        cancel_event=cancel_event,
        prove=prove,
        validate=validate,
        prepare_reference=prepare_reference,
    )
    if not inputs.converts_recordings and uses_local_service(speech.used):
        # A speech model on this computer needs the memory the sentence model
        # holds. A text being split just now is left to finish.
        sentence_segmenter.release_model(wait=False)
    stopped = renderer.run()
    if stopped is not None:
        return stopped
    result = _close_run(
        context, inputs, renderer, recording_progress, second_pass=second_pass is not None
    )
    if speech.note:
        result["speed_note"] = speech.note
    source_run_id = str(payload.get("auto_resume_source_generation_run_id") or "")
    if source_run_id:
        result["resumed_source_job_id"] = context._resume_generation_after_regeneration(
            inputs.run_id, source_run_id
        )
    if second_pass is not None and result["status"] == "completed":
        with_second_pass = _repair_timing if second_pass == "repair" else _regroup_passages
        with_second_pass(context, inputs.run_id, payload, result, progress, cancel_event, prove)
    return result


def _close_run(
    context: GenerationExecutionContext,
    inputs: RunInputs,
    renderer: SegmentRenderer,
    progress: Progress,
    *,
    second_pass: bool,
) -> dict[str, Any]:
    """Settle how the run ended, and say what it made and what is left."""

    failed = renderer.failed
    warnings = context._finalize_run_audio_verification(inputs.output_run_id)
    status, incomplete = finalize_generation_run(
        context.database,
        run_id=inputs.run_id,
        output_run_id=inputs.output_run_id,
        plan_revision_id=inputs.plan_revision_id,
        operation=inputs.operation,
        repair_requested=second_pass,
        declined=len(failed),
        nothing_spoken=not renderer.generated and renderer.last_refusal is not None,
        keep_parent_completed=bool(failed)
        and all(item.get("kept_previous_take") for item in failed),
    )
    if status == "failed" and renderer.last_refusal is not None:
        renderer.keep_failures()
        raise renderer.last_refusal
    if status == "paused":
        message = "Generation paused"
    elif status in {"cancel_requested", "canceled"}:
        message = "Generation canceled"
    elif status == "completed":
        message = "Generation run complete"
    else:
        left = [f"{incomplete} segment(s) remain"] if incomplete else []
        if failed:
            left.append(f"{len(failed)} declined or without audio")
        message = "Generation saved; " + ", ".join(left)
    progress(1.0, message)
    return {
        "generation_run_id": inputs.run_id,
        "status": status,
        "generated": renderer.generated,
        "skipped": renderer.skipped,
        "remaining": incomplete,
        "verification_warnings": warnings,
        **({"failed_segments": failed} if failed else {}),
    }


def _repair_timing(
    context: GenerationExecutionContext,
    run_id: str,
    payload: dict[str, Any],
    result: dict[str, Any],
    progress: Progress,
    cancel_event: threading.Event,
    prove: Prove,
) -> None:
    """Fit the finished voiceover to its film; a failure leaves the recordings as they are."""

    status = result["status"]
    try:
        with generation_child_scope(prove(None), payload):
            result.update(
                context._repair_early_generation_blocks(
                    run_id,
                    lambda value, detail=None: progress(0.85 + 0.14 * value, detail),
                    cancel_event,
                )
            )
    except Exception:
        context._logger.warning(
            "Optional voiceover repair could not finish; the generated audio remains available.",
            exc_info=True,
        )
        result["early_repair_status"] = "failed"
    finally:
        result["status"] = restore_optional_pass_status(context.database, run_id, status)
    if result.get("repaired_blocks"):
        result["source_generation_run_id"] = run_id
        result["generation_run_id"] = result["repaired_generation_run_id"]
    progress(
        1.0,
        "The timing was not checked; the recordings are as they were."
        if result.get("early_repair_status") == "failed"
        else result.get("repair_message")
        or f"Voiceover timing checked; {result.get('repaired_blocks', 0)} block(s) repaired",
    )


def _regroup_passages(
    context: GenerationExecutionContext,
    run_id: str,
    payload: dict[str, Any],
    result: dict[str, Any],
    progress: Progress,
    cancel_event: threading.Event,
    prove: Prove,
) -> None:
    """Join passages that speak better together; a failure leaves the recordings as they are."""

    status = result["status"]
    try:
        with generation_child_scope(prove(None), payload):
            result.update(
                context._regroup_generation_blocks(
                    run_id,
                    lambda value, detail=None: progress(0.85 + 0.14 * value, detail),
                    cancel_event,
                )
            )
    except Exception:
        context._logger.warning(
            "Optional voiceover regroup could not finish; the generated audio remains available.",
            exc_info=True,
        )
        result["regroup_status"] = "failed"
    finally:
        result["status"] = restore_optional_pass_status(context.database, run_id, status)
    if result.get("regrouped_groups"):
        result["source_generation_run_id"] = run_id
        result["generation_run_id"] = result["regrouped_generation_run_id"]
    # A plan edited meanwhile is said as such, not as "0 groups regenerated".
    if result.get("regroup_message"):
        progress(1.0, result["regroup_message"])
    elif result.get("regroup_status") == "already_attempted":
        progress(1.0, "Regrouping stopped earlier; the groups accepted then are kept.")
    elif result.get("regroup_status") == "skipped_active_plan_changed":
        progress(1.0, "Regroup skipped: speech plan was edited during generation")
    elif result.get("regroup_status") == "failed":
        progress(1.0, "The passages were not regrouped; the recordings are as they were.")
    else:
        progress(
            1.0,
            f"Voiceover regroup checked; {result.get('regrouped_groups', 0)} group(s) regenerated",
        )
