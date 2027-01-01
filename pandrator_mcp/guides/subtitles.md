# Subtitles

## From the film to the file

Calls that write also take an `idempotency_key`; what holds for all tools is in `overview`.

1. `pandrator_create_session(name, workflow_kind="subtitles", source_language="en", target_language="de")`
2. `pandrator_browse_local_sources(root_name)`: find the film.
3. `pandrator_import_local_source(session_id, root_name, relative_path, expected_session_revision=1)`
4. `pandrator_plan_workflow(session_id, target_stage="transcribe")`
5. `pandrator_execute_workflow_plan(plan_id, plan_digest, accepted_confirmations)`
6. `pandrator_get_work(work_id, wait_seconds=45)` until it succeeded.
7. `pandrator_create_dispatch_run(session_id, kind="correction")`; then claim and submit as the next
   actions say, until `run_status` is `completed`.
8. The same with `kind="translation"`.
9. `pandrator_plan_workflow(session_id, target_stage="export", export_mode="subtitles", subtitle_selection="translation")`,
   then steps 5 and 6 again.
10. `pandrator_download_artifact(artifact_id)`

## If something is different

**Only the spoken language is wanted:** leave out step 8 and export with
`subtitle_selection="source"`. A subtitles project exports the source language when
`subtitle_selection` is left out, also after a translation.

**There are captions already:**
`pandrator_import_subtitles(stage="transcription", expected_revision=0)` takes the place of steps 2
to 6, with the text in `srt_content` or a file from an approved folder in `filename`. If the SRT or
VTT was attached as the source, `pandrator_adopt_subtitle_source` makes captions of it.

**There is an approved translation as a file:** `pandrator_import_subtitles` with
`stage="translation"` instead of step 8. Text, times and line breaks stay as they are, and each
caption is linked to the source. Read `mismatches`: captions without a source caption, and the other
way round. Over captions that are there it makes a new revision, without their marks, notes and
speakers.

**The person wants the configured model to do it:** plan `target_stage="correct"` or `"translate"`
and execute that. It sends the text to the provider the plan names.

**Only a transcript is wanted:** see `workflows`, no project needed.

**It should be a transcript or VTT:** `export_mode="text"`, or `subtitle_format="vtt"`.

**The captions should be in the film:** use a `voiceover` project with `export_mode="media"`,
`audio_mode="preserve"` and `subtitle_mode="soft"` (tracks to choose from) or `"burned"` (in the
picture). `subtitle_selection="dual"` takes source and translation. A language that does not exist
stops the plan; none is put in its place.

**The recognition is poor, or the speakers should be told apart:** section `stt` has `stt_engine`,
`stt_language`, `diarization_enabled` and more (`pandrator_describe_parameters(sections=["stt"])`).
Then plan `target_stage="transcribe"` again; do it before you correct.

**Captions overlap:** set `clamp_overlaps` in section `subtitles`. The export then ends a caption
before the next begins, and says how many it trimmed or could not.

## Changing single captions

- Read them with `pandrator_preview_subtitles(session_id, stage)`, which gives the revision; `query`
  finds words, `around_ordinal` shows a place.
- `pandrator_patch_subtitle_cues` changes captions by `ordinal`: `text`, `speaker`, `start_ms`,
  `end_ms`.
- `pandrator_replace_subtitle_text` replaces a word everywhere. Look first with `dry_run=true`.
- One caption can hold several passages (the units of a correction or translation). The two tools
  above refuse it. Then read `pandrator_preview_subtitle_passages(session_id, artifact_id)` and give
  its hashes and revision to `pandrator_patch_subtitle_passages` with only the changed passages.
  `starts_new_turn=true` marks a new speaker without a name.

Passage IDs, caption ordinals and the `cue_id` of a batch are three different numberings. An earlier
stage that is changed makes the later ones out of date: look at `pandrator_get_workflow` before you
go on. `pandrator_get_workflow_inputs` shows which text the translation reads, and
`pandrator_select_workflow_input` pins another.

## Correcting well

- Recognition gets names, places and terms wrong. Word hints (`stt_hotwords`) do not mend that
  reliably, so check them while correcting.
- `correction_style="publishable"` is the default and removes "uh", "um" and false starts;
  `"faithful"` keeps them. A passage you return no edit for stays word for word. When the run has
  finished, `pandrator_get_dispatch_run` has a `filler_check` (English only): mend the passages it
  lists before you translate.
- Captions are written language. Numbers, names and units are written as readers expect them; how
  something is pronounced belongs in the speech text (`audiobooks`, `voiceover-and-dubbing`).
- To correct a translation, create a run with `kind="correction"` and the translation as
  `source_artifact_id`. The result is a new revision of the translation.
- To split a passage between two words, `pandrator_inspect_dispatch_split_boundaries` lists the
  places with their times while you hold the batch. Use their IDs in `split_boundary_ids`.

**You cannot tell what was said:** `pandrator_get_subtitle_evidence_routes(session_id)` names the
engines that can listen again, `pandrator_request_subtitle_evidence` has them hear one caption,
`pandrator_get_subtitle_evidence` shows what each understood, and
`pandrator_resolve_subtitle_evidence` records the decision. Change the caption yourself. What stays
uncertain, mark as uncertain (`review_state="uncertain"`); do not invent it.

Before delivery read the plan's `subtitle_review` and the export's `subtitle_diagnostics`: they
count captions that are too fast, too long or too short. They change nothing.
