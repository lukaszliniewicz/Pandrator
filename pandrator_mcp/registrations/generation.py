"""Generation MCP registration boundaries share the adapter's guarded calls."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any, Literal

from pydantic import Field

from ..context import McpRuntime
from ..native_enums import NativeNullableEnum
from ..schemas import (
    AssembleGenerationRunInput,
    GenerateSpeechPlanInput,
    ListGenerationRunsInput,
    ListGenerationSegmentsInput,
    ListSpeechPlanRevisionsInput,
    PrepareSpeechPlanInput,
    RegenerateSegmentsInput,
    RepairGenerationTimingInput,
    ReviewSpeechPlanInput,
    ReviseSpeechBlockPlanBatchInput,
    ReviseSpeechBlockPlanInput,
    SelectTakeInput,
    SpeechPlanStatusInput,
    UpdateGenerationSegmentBatchItem,
    UpdateGenerationSegmentInput,
    UpdateGenerationSegmentsInput,
)
from ..schemas.common import IdempotencyKey
from ..schemas.generation import (
    CLEAR_SEGMENT_PAUSE_DESCRIPTION,
    MAX_SEGMENT_PAUSE_MS,
    SEGMENT_PAUSE_DESCRIPTION,
    GenerationTopologyEdit,
)
from ..schemas.generation_fields import GenerationSegmentField
from ..tools import (
    assemble_generation_run,
    generate_speech_plan,
    list_generation_runs,
    list_generation_segments,
    list_speech_plan_revisions,
    prepare_speech_plan,
    regenerate_segments,
    repair_generation_timing,
    review_speech_plan,
    revise_speech_block_plan,
    revise_speech_block_plan_batch,
    select_take,
    speech_plan_status,
    update_generation_segment,
    update_generation_segments,
)

_ALLOW_WITHOUT_SPEAKER_PLAN = (
    "Start a cast run although an earlier speech-plan revision adopted a speaker plan "
    "this revision lacks. Prefer copying that plan with pandrator_create_performance_plan."
)


def register_generation_plan_tools(
    server: Any,
    runtime: McpRuntime,
    _call: Callable[..., dict[str, Any]],
    _call_with_validated_input: Callable[..., dict[str, Any]],
    *,
    read_only: Any,
    write_action: Any,
    response: Callable[..., Any] = lambda envelope, _mode: envelope,
) -> None:
    """Register plan inspection/preparation at its original inventory position."""

    @server.tool(
        name="pandrator_list_generation_runs",
        title="List reviewable generation runs",
        annotations=read_only,
    )
    def generation_runs_tool(
        session_id: Annotated[str, Field(min_length=1, max_length=80)],
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
        include_repairs: bool = False,
        view: Literal["compact", "full"] = "compact",
        generation_run_id: str | None = None,
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """List generation runs for review or export selection.

        Use ``result_generation_run_id`` to select final audio; use the root
        run ID to select the original audio.
        """

        return response(
            _call_with_validated_input(
                list_generation_runs,
                runtime,
                ListGenerationRunsInput,
                {
                    "session_id": session_id,
                    "limit": limit,
                    "include_repairs": include_repairs,
                    "view": view,
                    "generation_run_id": generation_run_id,
                },
            ),
            response_mode,
        )

    @server.tool(
        name="pandrator_list_generation_segments",
        title="List generation segments and audio takes",
        annotations=read_only,
    )
    def generation_segments_tool(
        session_id: Annotated[str, Field(min_length=1, max_length=80)],
        cursor: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=200)] = 25,
        generation_run_id: Annotated[str | None, Field(max_length=80)] = None,
        plan_revision_id: str | None = None,
        view: Literal["full", "compact", "provenance", "review"] = "compact",
        doubtful_only: bool = False,
        fields: list[GenerationSegmentField] | None = None,
        segment_ids: Annotated[list[str] | None, Field(min_length=1, max_length=100)] = None,
        end_ordinal: int | None = None,
        around_ordinal: int | None = None,
        source_cue_id: str | None = None,
        radius: Annotated[int, Field(ge=0, le=25)] = 2,
        audio_version_side: Literal["before", "after"] = "after",
        operation: Literal["summary", "full"] = "summary",
        search: Annotated[str | None, Field(min_length=1, max_length=1000)] = None,
        match_case: bool = False,
        whole_word: bool = False,
        text_field: Literal["text", "spoken"] = "text",
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """List generation segments: text, state and the chosen take (effective_take).

        To find a passage, give some of its words as search: only the blocks that
        contain them come back, with their text, ID and revision. The spoken form
        can differ from the text, for example in numbers; text_field="spoken"
        searches in that.

        The default view is short. To see every take of a block, for example
        before pandrator_select_take, give segment_ids with view="full" or
        fields=["takes"]. view="full" also adds voices and provenance.

        view="review" is the short list for reviewing a speech plan: times, text,
        the pauses before, inside and after each block, why it starts there and
        its doubts (up to 200 per page). doubtful_only keeps the blocks with at
        least one doubt.

        operation_json leaves out values over 4 KB (such as a restore's per-segment
        mapping and lineage) and names them in operation_json_omitted; pass
        operation="full" to get the whole operation.
        """

        return response(
            _call_with_validated_input(
                list_generation_segments,
                runtime,
                ListGenerationSegmentsInput,
                {
                    "session_id": session_id,
                    "cursor": cursor,
                    "limit": limit,
                    "generation_run_id": generation_run_id,
                    "plan_revision_id": plan_revision_id,
                    "view": view,
                    "doubtful_only": doubtful_only,
                    "fields": fields,
                    "segment_ids": segment_ids,
                    "end_ordinal": end_ordinal,
                    "around_ordinal": around_ordinal,
                    "source_cue_id": source_cue_id,
                    "radius": radius,
                    "audio_version_side": audio_version_side,
                    "operation": operation,
                    "search": search,
                    "match_case": match_case,
                    "whole_word": whole_word,
                    "text_field": text_field,
                },
            ),
            response_mode,
        )

    @server.tool(
        name="pandrator_get_speech_plan_status",
        title="Inspect speech-plan review status",
        annotations=read_only,
    )
    def speech_plan_status_tool(
        session_id: str, response_mode: Literal["standard", "structured"] = "standard"
    ) -> dict[str, Any]:
        """Inspect current text input, active plan compatibility, review state, and revision guards. Revisions are summaries: reuse counts are checked for the active revision only, and repair-batch undo eligibility is not evaluated (can_undo, undo_disabled_reason, expected_revision_id and expected_state_hash are null, undo_checked is false). Read each item's audio_reuse_checked; the top-level flag describes the summary and stays false. If the active revision's counts time out or it is gone, its item stays unchecked and a warning names the code."""
        return response(
            _call_with_validated_input(
                speech_plan_status,
                runtime,
                SpeechPlanStatusInput,
                {
                    key: value
                    for key, value in locals().items()
                    if key in SpeechPlanStatusInput.model_fields
                },
            ),
            response_mode,
        )

    @server.tool(
        name="pandrator_prepare_speech_plan",
        title="Prepare a reviewable speech plan",
        annotations=write_action,
    )
    def prepare_speech_plan_tool(
        session_id: str,
        expected_revision: int,
        source_artifact_id: str,
        idempotency_key: IdempotencyKey,
        expected_plan_revision_id: str | None = None,
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """Deterministically prepare speech blocks from the selected subtitle/text artifact without starting synthesis.

        Blocks whose content did not change are kept with their audio, voices,
        marks and speaker-plan entries; only changed and new blocks need work.
        """
        return response(
            _call_with_validated_input(
                prepare_speech_plan,
                runtime,
                PrepareSpeechPlanInput,
                {
                    key: value
                    for key, value in locals().items()
                    if key in PrepareSpeechPlanInput.model_fields
                },
            ),
            response_mode,
        )

    @server.tool(
        name="pandrator_review_speech_plan",
        title="Mark the selected speech plan reviewed",
        annotations=write_action,
    )
    def review_speech_plan_tool(
        session_id: str,
        revision_id: str,
        content_signature: str,
        idempotency_key: IdempotencyKey,
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """Record review only when the active plan still has the inspected content signature."""
        return response(
            _call_with_validated_input(
                review_speech_plan,
                runtime,
                ReviewSpeechPlanInput,
                {
                    key: value
                    for key, value in locals().items()
                    if key in ReviewSpeechPlanInput.model_fields
                },
            ),
            response_mode,
        )

    @server.tool(
        name="pandrator_list_speech_plan_revisions",
        title="List versioned speech plans",
        annotations=read_only,
    )
    def speech_plan_revisions_tool(
        session_id: str,
        limit: int = 50,
        before_revision_number: int | None = None,
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """Inspect automatic/manual revision history and ancestry as summaries; reusable and stale take counts are checked for the active revision only, when it is on the returned page, and are split by reason (settings changed, not generated, identity unknown). Read each item's audio_reuse_checked; the top-level flag describes the summary and stays false. If the active revision's counts time out or it is gone, its item stays unchecked and a warning names the code."""
        return response(
            _call_with_validated_input(
                list_speech_plan_revisions,
                runtime,
                ListSpeechPlanRevisionsInput,
                {
                    key: value
                    for key, value in locals().items()
                    if key in ListSpeechPlanRevisionsInput.model_fields
                },
            ),
            response_mode,
        )

    @server.tool(
        name="pandrator_revise_speech_block_plan_batch",
        title="Atomically revise speech-block topology",
        annotations=write_action,
    )
    def speech_plan_batch_tool(
        session_id: str,
        expected_revision_id: str,
        operations: Annotated[list[GenerationTopologyEdit], Field(min_length=1, max_length=50)],
        idempotency_key: IdempotencyKey,
        view: Literal["summary", "full"] = "summary",
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """Apply up to 50 ordered split/merge edits atomically.

        A split names one segment and one boundary; a merge names a left and
        a right segment. A segment is chosen by ``segment_id`` (or
        ``left_segment_id``/``right_segment_id``) or by a nested selector with
        exactly one of ``segment_id``, ``ordinal``, ``source_cue_ids`` or
        ``result_ref``. A split boundary is exactly one of ``before_text``,
        ``after_text``, ``before_source_cue_id``, ``after_source_cue_id``,
        ``after_sentence`` or ``cursor``. Examples::

            {"action": "split", "label": "opening",
             "segment_id": "<id>", "boundary": {"before_text": "But then"}}
            {"action": "split", "segment": {"ordinal": 4},
             "boundary": {"after_sentence": 1}}
            {"action": "merge",
             "left_segment_id": "<id>", "right_segment_id": "<id>"}
            {"action": "merge", "left": {"result_ref": "opening.right"},
             "right": {"ordinal": 6}}

        A ``label`` makes the results addressable later in the same batch as
        ``label.left``/``label.right`` (split) or ``label`` (merge). Original
        ids are followed through earlier edits. Ambiguity rolls back the whole
        batch.
        """
        return response(
            _call_with_validated_input(
                revise_speech_block_plan_batch,
                runtime,
                ReviseSpeechBlockPlanBatchInput,
                {
                    key: value
                    for key, value in locals().items()
                    if key in ReviseSpeechBlockPlanBatchInput.model_fields
                },
            ),
            response_mode,
        )

    @server.tool(
        name="pandrator_generate_speech_plan",
        title="Generate a selected speech-plan revision",
        annotations=write_action,
    )
    def generate_speech_plan_tool(
        session_id: str,
        speech_plan_revision_id: str,
        idempotency_key: IdempotencyKey,
        stale_only: bool = False,
        missing_only: bool = False,
        view: Literal["compact", "full"] = "compact",
        admission: bool = True,
        settings_source: Literal["current", "matching_run", "run"] = "current",
        settings_source_run_id: Annotated[str | None, Field(min_length=1, max_length=80)] = None,
        allow_without_speaker_plan: Annotated[
            bool,
            Field(description=_ALLOW_WITHOUT_SPEAKER_PLAN),
        ] = False,
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """Synthesise audio for a prepared speech-plan revision, with the current project settings by default. It makes no plan: pandrator_prepare_speech_plan does that.

        stale_only and missing_only are mutually exclusive. Use settings_source='matching_run'
        to evaluate the selection with the latest compatible non-RVC run's frozen settings,
        or settings_source='run' with settings_source_run_id to replay a specific immutable
        settings snapshot. A missing matching run fails instead of falling back to current.
        """
        return response(
            _call_with_validated_input(
                generate_speech_plan,
                runtime,
                GenerateSpeechPlanInput,
                {
                    key: value
                    for key, value in locals().items()
                    if key in GenerateSpeechPlanInput.model_fields
                },
            ),
            response_mode,
        )


def register_generation_execution_tools(
    server: Any,
    runtime: McpRuntime,
    _call: Callable[..., dict[str, Any]],
    _call_with_validated_input: Callable[..., dict[str, Any]],
    *,
    write_action: Any,
    execute_action: Any,
    response: Callable[..., Any] = lambda envelope, _mode: envelope,
) -> None:
    """Register segment edits/execution at its original inventory position."""

    @server.tool(
        name="pandrator_revise_speech_block_plan",
        title="Revise generation speech-block topology",
        annotations=write_action,
    )
    def generation_topology_revision_tool(
        session_id: Annotated[str, Field(min_length=1, max_length=80)],
        expected_revision_id: Annotated[str, Field(min_length=1, max_length=80)],
        action: Literal["split", "merge", "restore", "resegment"],
        idempotency_key: IdempotencyKey,
        segment_id: Annotated[str | None, Field(min_length=1, max_length=80)] = None,
        cursor: Annotated[int | None, Field(strict=True)] = None,
        text_layer: NativeNullableEnum[Literal["display", "speech"]] = None,
        left_segment_id: Annotated[str | None, Field(min_length=1, max_length=80)] = None,
        right_segment_id: Annotated[str | None, Field(min_length=1, max_length=80)] = None,
        target_revision_id: Annotated[str | None, Field(min_length=1, max_length=80)] = None,
        segment_ids: list[str] | None = None,
        boundaries: list[int] | None = None,
        max_chars: int | None = None,
        view: Literal["summary", "full"] = "summary",
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """Split/merge/restore a plan, or draft a bounded audiobook resegmentation. Select contiguous segment_ids and exact joined-text boundaries or max_chars. Inspect the returned preview, then restore the draft to adopt it."""

        return response(
            _call_with_validated_input(
                revise_speech_block_plan,
                runtime,
                ReviseSpeechBlockPlanInput,
                {
                    "session_id": session_id,
                    "expected_revision_id": expected_revision_id,
                    "action": action,
                    "idempotency_key": idempotency_key,
                    "segment_id": segment_id,
                    "cursor": cursor,
                    "text_layer": text_layer,
                    "left_segment_id": left_segment_id,
                    "right_segment_id": right_segment_id,
                    "target_revision_id": target_revision_id,
                    "segment_ids": segment_ids,
                    "boundaries": boundaries,
                    "max_chars": max_chars,
                    "view": view,
                },
            ),
            response_mode,
        )

    @server.tool(
        name="pandrator_update_generation_segment",
        title="Update generation segment text, voice overrides or pause",
        annotations=write_action,
    )
    def generation_segment_update_tool(
        session_id: Annotated[str, Field(min_length=1, max_length=80)],
        segment_id: Annotated[str, Field(min_length=1, max_length=80)],
        expected_revision: Annotated[int, Field(ge=0)],
        idempotency_key: IdempotencyKey,
        text: Annotated[str | None, Field(min_length=1, max_length=2000, pattern=r"\S")] = None,
        optimized_text: Annotated[str | None, Field(max_length=2000)] = None,
        removed: bool | None = None,
        voice_id: Annotated[str | None, Field(max_length=100)] = None,
        voice: Annotated[str | None, Field(max_length=100)] = None,
        language: Annotated[str | None, Field(max_length=20)] = None,
        clear_voice_override: Annotated[
            bool,
            Field(
                description="Set true to inherit the project voice. Leave voice and voice_id unset; null by itself keeps the existing value."
            ),
        ] = False,
        silence_after_ms: Annotated[
            int | None,
            Field(ge=0, le=MAX_SEGMENT_PAUSE_MS, description=SEGMENT_PAUSE_DESCRIPTION),
        ] = None,
        clear_silence_after: Annotated[
            bool, Field(description=CLEAR_SEGMENT_PAUSE_DESCRIPTION)
        ] = False,
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """Update a generation segment's text, voice override or manual pause with revision guard.

        A manual pause change alone (silence_after_ms or clear_silence_after) keeps the segment,
        its speech-plan revision and its audio: the audio needs only re-assembly, and a reviewed
        speech plan reads as unreviewed until it is reviewed again.
        """

        return response(
            _call_with_validated_input(
                update_generation_segment,
                runtime,
                UpdateGenerationSegmentInput,
                {
                    "session_id": session_id,
                    "segment_id": segment_id,
                    "expected_revision": expected_revision,
                    "idempotency_key": idempotency_key,
                    "text": text,
                    "optimized_text": optimized_text,
                    "removed": removed,
                    "voice_id": voice_id,
                    "voice": voice,
                    "language": language,
                    "clear_voice_override": clear_voice_override,
                    "silence_after_ms": silence_after_ms,
                    "clear_silence_after": clear_silence_after,
                },
            ),
            response_mode,
        )

    @server.tool(
        name="pandrator_update_generation_segments",
        title="Atomically update reviewed generation segments",
        annotations=write_action,
    )
    def generation_segments_update_tool(
        session_id: Annotated[str, Field(min_length=1, max_length=80)],
        idempotency_key: IdempotencyKey,
        updates: Annotated[
            list[UpdateGenerationSegmentBatchItem],
            Field(min_length=1, max_length=100),
        ],
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """Atomically update reviewed speech text, exclude/restore blocks or set manual pauses. All supplied segment revisions must match; retained source subtitles and audio history are unchanged. changes.silence_after_ms sets a block's manual pause (0-60000 ms); changes.clear_silence_after=true or an explicit silence_after_ms null clears it, and the flag cannot be combined with a pause value; pause-only changes keep the speech-plan revision and its audio, so the audio needs only re-assembly; a reviewed speech plan reads as unreviewed until it is reviewed again."""

        return response(
            _call_with_validated_input(
                update_generation_segments,
                runtime,
                UpdateGenerationSegmentsInput,
                {
                    key: value
                    for key, value in locals().items()
                    if key in UpdateGenerationSegmentsInput.model_fields
                },
            ),
            response_mode,
        )

    @server.tool(
        name="pandrator_select_take",
        title="Select an alternative audio take for a generation segment",
        annotations=write_action,
    )
    def generation_select_take_tool(
        segment_id: Annotated[str, Field(min_length=1, max_length=80)],
        take_id: Annotated[str, Field(min_length=1, max_length=80)],
        expected_revision: Annotated[int, Field(ge=0)],
        idempotency_key: IdempotencyKey,
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """Select another take of a block. The answer is its id, new revision and active_take_id."""

        return response(
            _call_with_validated_input(
                select_take,
                runtime,
                SelectTakeInput,
                {
                    "segment_id": segment_id,
                    "take_id": take_id,
                    "expected_revision": expected_revision,
                    "idempotency_key": idempotency_key,
                },
            ),
            response_mode,
        )

    @server.tool(
        name="pandrator_regenerate_segments",
        title="Trigger targeted synthesis for specific generation segments",
        annotations=execute_action,
    )
    def generation_regenerate_segments_tool(
        session_id: Annotated[str, Field(min_length=1, max_length=80)],
        segment_ids: Annotated[list[str], Field(min_length=1, max_length=100)],
        idempotency_key: IdempotencyKey,
        generation_run_id: Annotated[str | None, Field(max_length=80)] = None,
        settings_source: Literal["current", "matching_run", "run"] = "current",
        settings_source_run_id: Annotated[str | None, Field(max_length=80)] = None,
        admission: bool = True,
        allow_without_speaker_plan: Annotated[
            bool,
            Field(description=_ALLOW_WITHOUT_SPEAKER_PLAN),
        ] = False,
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """Regenerate selected segments with current project settings by default.

        Use settings_source='matching_run' to repeat the latest compatible run's frozen settings,
        or settings_source='run' with settings_source_run_id to replay a specific historical
        settings snapshot. generation_run_id independently selects the audio/run lineage origin.
        """

        return response(
            _call_with_validated_input(
                regenerate_segments,
                runtime,
                RegenerateSegmentsInput,
                {
                    "session_id": session_id,
                    "segment_ids": segment_ids,
                    "idempotency_key": idempotency_key,
                    "generation_run_id": generation_run_id,
                    "settings_source": settings_source,
                    "settings_source_run_id": settings_source_run_id,
                    "admission": admission,
                    "allow_without_speaker_plan": allow_without_speaker_plan,
                },
            ),
            response_mode,
        )

    @server.tool(
        name="pandrator_repair_generation_timing",
        title="Find and repair speech blocks that end before their subtitles",
        annotations=execute_action,
    )
    def generation_repair_timing_tool(
        generation_run_id: Annotated[str, Field(min_length=1, max_length=80)],
        preview: bool = True,
        idempotency_key: IdempotencyKey | None = None,
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """Find and repair speech blocks that finish well before their subtitles, on a completed voiceover run. preview=true lists the candidates and the estimated synthesis calls; preview=false queues the repair with the current repair thresholds. A pass that accepted a repair and then stopped is continued from where it stopped, with the thresholds it began with; naming its root run or an accepted repair child gives the same job."""

        return response(
            _call_with_validated_input(
                repair_generation_timing,
                runtime,
                RepairGenerationTimingInput,
                {
                    key: value
                    for key, value in locals().items()
                    if key in RepairGenerationTimingInput.model_fields
                },
            ),
            response_mode,
        )

    @server.tool(
        name="pandrator_assemble_generation_run",
        title="Assemble the session using takes current at a generation run",
        annotations=execute_action,
    )
    def generation_assemble_tool(
        session_id: Annotated[str, Field(min_length=1, max_length=80)],
        idempotency_key: IdempotencyKey,
        generation_run_id: Annotated[str | None, Field(max_length=80)] = None,
        audio_version_side: Literal["before", "after"] = "after",
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """Assemble the whole session, using the selected/current takes at that run. For a single review clip, download the generation take artifact exposed by pandrator_list_generation_segments instead."""

        return response(
            _call_with_validated_input(
                assemble_generation_run,
                runtime,
                AssembleGenerationRunInput,
                {
                    "session_id": session_id,
                    "generation_run_id": generation_run_id,
                    "idempotency_key": idempotency_key,
                    "audio_version_side": audio_version_side,
                },
            ),
            response_mode,
        )
