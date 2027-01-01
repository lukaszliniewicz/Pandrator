# Pandrator workflows

Pandrator organizes creative work in sessions. A session fixes the workflow
kind, languages, included stages, settings revisions, source artifacts, and
selected outputs. A stage reads a selected artifact and creates a new artifact;
it does not silently overwrite an earlier revision.

The supported workflow kinds are:

- **Audiobook** for document cleanup, narration segmentation, optional
  text-to-speech optimization, generation, assembly, and export.
- **Subtitles** for transcription, correction, optional translation, comparison,
  and subtitle or transcript export.
- **Voiceover** for the subtitle pipeline plus generated speech, assembly or
  mixing, and media export. The underlying application also calls this the
  dubbing pipeline.
- **Media edit** for transcript-guided video cuts, reviewable timing evidence,
  reversible edit revisions, and rendering.

For transcription alone, use `pandrator_transcribe` without creating a session.
Supply a file relative to an approved MCP-host source root, or a base64 clip
up to 8 MiB, a stable idempotency key, and `format=txt|srt|json`. The tool
uploads the source and waits at most the server ceiling, 45 seconds by default;
pending work returns a temporary transcription ID. Retrieve it with `pandrator_transcription_get` and page large
results with `pandrator_transcription_result`. Results expire one hour after
completion. `pandrator_transcription_cancel` stops work and
`pandrator_transcription_delete` removes temporary data. Recognition uses the
configured STT defaults, including the configured local/cloud service.

For an unfamiliar request, start with `pandrator_recommend_next_steps`, then
read this guide and the workflow-specific guide it identifies. Use this
inspect-first sequence:

1. Inspect target status and capabilities. Target status reports requested and
   granted application scopes plus the names of approved local roots.
2. Inspect existing sessions before creating another with the same purpose.
3. For a sidecar-host file, browse an approved named root and import only the
   returned relative path. Import automatically resumes byte transfer and
   attaches the immutable source with the inspected session revision. While
   `state` is not `completed`, repeat the same call to wait for it.
4. Inspect the session, workflow snapshot, source, and selected artifact
   revisions.
5. Use a passive dispatcher when the MCP host model should perform correction,
   translation, document cleanup, or speech optimization. Claim one packet,
   submit the matching typed result, and continue until complete. Subtitle
   and speech runs may use bounded parallel waves; source-cleaning phases
   remain sequential.
6. Before speech generation, inspect the live TTS catalog and apply exact
   service, model, and voice IDs to the current TTS settings revision. User
   examples are not guaranteed catalog identifiers.
7. Preview an exact workflow plan, including provider disclosures.
8. Ask the user to approve every confirmation listed in the plan's
   `required_confirmations` and in the execute action's
   `needs_your_users_consent`. The action leaves `accepted_confirmations` empty
   on purpose; pass the approved values yourself before executing.
9. Execute once and poll the returned durable work reference to terminal.
10. Review generation runs and artifacts. Create one typed export plan per
    requested output variant, execute it, and poll it to terminal.
11. Download requested immutable artifacts to the approved local output root
    and report both artifact IDs and local paths. A file is there only when the
    download's `state` is `completed`; otherwise call again with the same
    arguments.

Planning and execution are separate on purpose. A plan becomes stale when a
relevant session, source, setting, provider, or selected artifact changes.
Re-plan instead of attempting to work around a stale-plan failure.

Orchestrated plans default to compact packets with one copy of each phase's
create arguments. Subtitle, speech-optimization and performance claims also
default to compact; request `packet_format=standard` for full object layouts.
Retain manifests before requesting cache omission, choose boundary context at
setup, and submit only the required typed results. Performance create/get
return metadata by default; use `include_units=true` for a bounded review page.

The model never chooses a filesystem root, connection origin, upload chunk
size, credential, or download transport. Those are sidecar/operator policy.
Expected tool failures are typed `isError` results; inspect their code and
retryability instead of guessing from prose.

## Media editing

For a media-edit session, `pandrator_plan_media_edit_workflow` returns a live,
read-only procedure. It inspects the session, workflow, media-edit readiness,
and STT settings before suggesting exactly one next action. The procedure is
ordered as source setup, STT settings, transcript or caption timing, media-edit
preparation, passive whole-recording proposal, human/model review, and render;
it can optionally finish by downloading the sole current `media_edit_media`
artifact, or by listing candidates when selection is ambiguous. The file is
there only when the download's `state` is `completed`; otherwise call again with
the same arguments.

If no suitable session exists, create one with `workflow_kind=media_edit`;
`edit_media` is a supported included-stage value. Then either attach sources
yourself with `role=primary` and `role=transcript`, or pass approved source
references to the procedure planner so it returns the appropriate attachment
as its next action.

Use `transcript_mode=auto` to prefer an attached transcript (or a supplied
transcript source) and otherwise use ASR. In caption mode, the planner applies
the selected CTC, CTC-with-ASR-fallback, or ASR alignment settings. An attached
transcript remains authoritative: explicitly requesting ASR while captions are
attached is a blocking state, not permission to overwrite those captions.
The default `caption_alignment_ctc_model=auto` selects Qwen3 for Japanese, Chinese,
Korean and Cantonese and Canary CTC for other supported languages. Explicit
`qwen3-forced-aligner` also supports English, French, German, Italian, Portuguese,
Russian and Spanish. Qwen3 is non-autoregressive, not CTC; historical setting keys
remain compatible. It uses the installed audio.cpp CLI and a pinned, SHA-256-verified
1.13 GB model cached on first use. Audio and transcripts stay local. Up to eight
bounded audio/transcript pairs share a model load. Rejected cues retain original
timing. Select the source/audio language, not the translation target.

`pandrator_get_media_edit` includes `plan.timing_diagnostics` in its summary:
overlapping cue and word counts, backwards word starts, and bounded examples
with cue IDs and one-based word positions. Full state adds each cue's
`timing_flags`. These are read-only observations, not permission to sort words
by timestamp or guess replacement timings. Inspect the source audio before
changing timing; overlapping speakers can be intentional. Media-edit dispatch
includes the aggregate counts while keeping its cue-only evidence contract.

New proposals retain earlier cuts and their reasons, adding removals to the
current retained timeline. An empty proposal keeps the existing cuts. To restore
removed material, explicitly update the keep ranges before requesting another
proposal.

The passive proposal is never auto-approved. First call
`pandrator_list_media_edit_cuts` with the returned session and revision, then
call `pandrator_inspect_media_edit_boundary` for each relevant start/end edge.
Use `pandrator_refine_media_edit_boundary` for one edge at a time, then
re-list and re-inspect the changed revision before executing the planner's
gated `pandrator_update_media_edit(reviewed=true)` action. Only a reviewed
revision may be rendered. The planner is a live procedure rather than an
atomic snapshot; re-inspect after every action and monitor workflow plans or
durable work with their returned actions.

Recording and transcript files may be imported only from a named,
operator-approved local source root returned by
`pandrator_browse_local_sources`. Relative paths must be selected from that
browse result and may not escape the approved root.

## Existing audio and pronunciation edits

For an export from completed audio, use `pandrator_plan_export_variant` with the
selected run ID, or with `current_recordings=true` for the recording chosen now
for every passage, whichever run made it, and `response_mode="structured"`. It
creates an export-only snapshot rather than proposing upstream synthesis. General `plan_workflow`
accepts `continuation=false` for direct-stage plans; orchestration can pin
`generation_run_id` with no preceding passive stages. Plan snapshots are writes;
review and execution are separate operations.

Pronunciation entries have typed list/create/update/delete tools. Filter by text,
language, status and global/session scope. Update/delete require the current entry
revision. Creation is not idempotent: inspect after an uncertain response before
retrying. Dictionary changes retain existing recordings and manual speech text;
prepare speech text again and refresh changed audio. A one-off respelling can use
`update_generation_segments.optimized_text` without changing display/subtitle text.

Explicit speech-plan preparation and Segment narration report `audio_reuse`
counts. A block whose content did not change is kept: it is the same block with
its recordings, counted whenever it has audio, without comparing that audio with
the current settings (the start preview says whether it still matches). A block
written in place of exactly one earlier block (the same words with another
pause, paragraph flag, markup or cue window) is offered that block's recording,
which it gets when the recording is a completed take of the same spoken text
made with the identity the new block would be rendered with now. Other new
blocks can still inherit a recording by provenance from an earlier plan, when
the source, spoken text, model, voice and delivery identity agree; narration
without document provenance also requires the same source artifact and source
references. A refused pair is counted under its reason (a changed word is
`synthesized_text_changed`). Blocks cut from or joined out of others need new
audio. Historical recordings and sound-cue placement remain separate.

Plan status and revision history return revision summaries. Reuse counts are
checked only for the active revision, and only when it is listed: in the returned
page of revision history, or among the latest 100 entries of plan status. Other
revisions show `audio_reuse_checked: false` with null counts. Read each item's
flag; the top-level `audio_reuse_checked` describes the summary and stays false.
Reading the active revision is a second request after the summary, so a call can
take up to twice the application request timeout. If that request times out, the
application is unavailable, the answer is too large, the revision is gone or its
answer lacks the counts, the active item also shows `audio_reuse_checked: false`
and a warning names the code.
Plan status also leaves repair-batch undo eligibility unevaluated
(`repair_batch.can_undo`, `undo_disabled_reason`, `expected_revision_id` and
`expected_state_hash` are null, and `undo_checked` is false). No MCP tool reads
reuse counts of other revisions or undo eligibility; the web app's speech plan
history shows both.
