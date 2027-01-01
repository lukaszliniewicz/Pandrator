# Projects, plans and single tasks

## Kinds of project

`pandrator_create_session` takes `workflow_kind`: `audiobook` for a text that is read aloud,
`subtitles` for captions and transcripts, `voiceover` for speech in time with a recording, and
`media_edit` for cutting a recording by its words. `included_stages` can name the stages the project
shall have (`transcribe`, `correct`, `translate`, `clean_source`, `prepare_text`, `optimize_tts`,
`generate_audio`, `export`, `edit_media`); left out, a plan still finds the way to its target.
`pandrator_update_session` changes the name, languages or stages later. `pandrator_get_workflow`
shows every stage with its state.

A source comes in with `pandrator_import_local_source` (a file in an approved folder),
`pandrator_create_text_source` (text from the chat), `pandrator_import_source_url` (a public
address, fetched by the Pandrator host, so only for an Administrator; each call downloads again) or
`pandrator_attach_existing_source` (one that `pandrator_list_sources` shows).

## Plans

`pandrator_plan_workflow` describes the way to `target_stage`. `ordered_steps` says for each stage
whether it runs or is reused, and the plan lists services, costs, warnings and confirmations;
`pandrator_execute_workflow_plan` carries it out. It is good for 30 minutes and for the state it
saw: after a change, or on a stale plan, plan again.

- `continuation=false` runs only the target, from what is there.
- `reuse_stages` keeps an earlier result although its settings or source changed; `rerun_stages`
  makes a current one again; neither goes with `continuation=false`. A correction or translation you
  submitted yourself, or edited, is reused by itself (`reuse_basis`); a translation runs again when
  the target language changes.
- `overrides` changes settings for this run only.
- `passive_stages` names stages whose text you write yourself. The answer is then the order of the
  work with the first call and no plan to execute. It leads to `generate_audio` or `export`. An
  export with generated speech is refused behind them: end at `generate_audio`, then plan the
  export. How the batches work is in `durable-work`.

## Only a transcript

`pandrator_transcribe` needs no project. `source` is a file in an approved folder
(`kind="local_file"`, `root_name`, `relative_path`) or a clip of up to 8 MiB (`kind="base64"`),
`format` is `txt`, `srt` or `json`. Language, engine and model come from the saved defaults unless
you name them; `language="auto"` asks for detection. If it is not finished, wait with
`pandrator_transcription_get(id, wait_seconds=30)`. Read the text page by page with
`pandrator_transcription_result`; it is deleted an hour after it was finished, or by
`pandrator_transcription_delete`. `pandrator_transcription_cancel` stops it.

## Media editing

To cut a recording by its words, use a `media_edit` project.
`pandrator_plan_media_edit_workflow(session_id, instructions)` reads its state and names one next
action at a time: attach the recording (role `primary`) and a transcript (role `transcript`), time
the words, prepare, propose cuts, review, render. Call it again after each step.

- **Captions that are attached win.** `transcript_mode="asr"` beside them stops the procedure; ask
  the person which to use. `caption_alignment_ctc_model="auto"` picks the aligner for the language
  that is spoken.
- **Proposing.** Propose the cuts yourself with `pandrator_create_media_edit_dispatch_run` (one
  batch for the whole recording), or let the configured model do it with
  `pandrator_propose_media_edit`. A new proposal adds to the cuts that are there; an empty one keeps
  them. To bring something back, set the keep ranges with `pandrator_update_media_edit`.
- **Reviewing.** List the cuts with `pandrator_list_media_edit_cuts`, look at each edge with
  `pandrator_inspect_media_edit_boundary` and move one edge at a time with
  `pandrator_refine_media_edit_boundary`. Each move makes a new revision, so list again. Then
  confirm with `pandrator_update_media_edit(reviewed=true)`; only a reviewed revision can be
  rendered.
- **Timing doubts.** `pandrator_get_media_edit` reports overlapping cues and words that start
  backwards in `plan.timing_diagnostics`. Two people may be speaking at once: check the recording,
  and do not sort or guess times. A cut inside a caption without complete word times fails with
  `media_edit_word_timing_incomplete`.
- **Rendering.** `pandrator_render_media_edit` writes the recording and `media_edit_subtitles`, the
  captions on the new timeline. `pandrator_prepare_media_edit(force=true)` prepares again and keeps
  the cuts while the recording is the same. After any change render again and plan the export anew.
