# Voiceover and dubbing

## From the film to the dubbed film

Calls that write also take an `idempotency_key`; what holds for all tools is in `overview`.

1. `pandrator_create_session(name, workflow_kind="voiceover", source_language="en", target_language="de")`
2. `pandrator_browse_local_sources(root_name)`: find the film.
3. `pandrator_import_local_source(session_id, root_name, relative_path, expected_session_revision=1)`
4. `pandrator_plan_workflow(session_id, target_stage="transcribe")`
5. `pandrator_execute_workflow_plan(plan_id, plan_digest, accepted_confirmations)`
6. `pandrator_get_work(work_id, wait_seconds=45)` until it succeeded.
7. `pandrator_create_dispatch_run(session_id, kind="correction")`; claim and submit as the next
   actions say.
8. The same with `kind="translation"`.
9. `pandrator_get_voice_catalog(session_id, language="de")`
10. `pandrator_configure_tts(session_id, service_id, model, voice, expected_revision=0)`
11. `pandrator_plan_workflow(session_id, target_stage="generate_audio")`: `speech_input` must be the
    translation. Then steps 5 and 6.
12. `pandrator_plan_workflow(session_id, target_stage="export", generation_run_id, export_mode="media")`,
    then steps 5 and 6.
13. `pandrator_download_artifact(artifact_id)`

## Read the export plan first

- **Soundtrack.** `audio_mode="mixed"` keeps the original sound under the voice, `"dubbing_only"`
  replaces it, `"preserve"` exports the original. Left out, the project's value holds; the plan
  shows it and where it comes from. A film with sound normally wants `mixed`.
- **Lag.** `speech_timing.timing_drift` says how far the speech trails the picture:
  `worst_block_lag_ms`, `worst_cue_lag_ms`, `late_cues`, `final_drift_ms`. Tell the person about a
  lag of seconds before you export.
- **The end.** `speech_timing.tail.outcome` says what happens when the speech is longer than the
  film: `extend` holds the last picture, `stops` ends the export before it renders, `fails` means an
  audio export held to the length of the source cannot be made. The plan's warnings name the
  setting.
- **Captions.** `subtitle_mode` is `none`, `soft` or `burned`; `subtitle_selection` is `source`,
  `translation` or `dual`. `subtitle_text_source="selected_artifact"` shows the chosen captions as
  they are, also passages left out of the speech.
- **Which recordings.** `export_audio` names them; see `artifacts-and-revisions`.

Plan each file on its own: the dub, an audio file (`export_mode="audio"`), subtitles.

## If something is different

**The captions or the translation exist already:** import them as `subtitles` describes, in place of
steps 4 to 8. The recording is still needed for its sound and picture.

**The film is at a public address:** `pandrator_import_source_url`; see `workflows`.

**The plan would speak the wrong language:** a finished translation becomes the speech text by
itself, unless somebody chose another text before. `pandrator_get_workflow_inputs` shows the choice;
change it with `pandrator_select_workflow_input(consumer="generation", role="translation")`.

**The speech runs late or too fast:** shorten the translation, or only its spoken form with
`optimized_text`. `synchronization_speed` in section `audio` (1.15) sets how much speech may be
hurried; the plan warns above 1.2.

**The original sound is too loud or too quiet:** `mix_ducking` (`off` to `very_strong`),
`mix_source_gain_db` and `mix_voice_lufs` in section `output`. It needs a new export, no new speech.

**The speech ends well before the caption:** after a full run Pandrator repairs that by itself where
the settings allow it. `timing_repair` in the finished operation says what was done or why it was
skipped, and `result_generation_run_id` names the run to export. `no_effect` means that nothing had
to be split, `skipped` that nothing was checked, `partial` that not every block could be checked or
repaired. `pandrator_repair_generation_timing(generation_run_id)` looks at a finished run and lists
candidates; `preview=false` with an `idempotency_key` repairs them. It needs a run on the active
speech plan and refuses one with several voices or speech directions: split the block with
`pandrator_revise_speech_block_plan`.

**Only times of captions changed:** `pandrator_prepare_speech_plan` keeps every recording. Export
with `current_recordings=true`. Do not plan `generate_audio`: it would record everything again.

**One line is wrong, a name is said wrongly, a word should be spoken but not shown:** as in
`audiobooks`. `removed=true` in `pandrator_update_generation_segments` takes a passage out of the
speech and the captions made from it.

**The film must be cut:** cut it first in a `media_edit` project (`workflows`).

## Several languages from one recording

Use one source project and a translation project with a branch for each language. The order matters,
since each step fixes the one before it.

1. **Cut first.** If the recording is cut, the source is a `media_edit` project; its branches are
   voiceover projects all the same. Render it before you correct.
2. **Correct** the captions of the source; after a cut its `media_edit_subtitles`, not the
   transcript from before. `pandrator_create_dispatch_run` warns when the text is on the old
   timeline. Mend what `filler_check` lists: every translation copies the source, and later changes
   do not reach the branches.
3. **Create** it with
   `pandrator_create_translation_project(session_id, checkpoint_artifact_id, expected_revision)`,
   the corrected text as checkpoint. Wait with `pandrator_get_work`, then read
   `pandrator_get_translation_project`. `create_planned_branches=true` also makes the languages
   already chosen; `pandrator_create_translation_branches` adds others.
4. **Settings** for all languages: `pandrator_patch_translation_project_settings`, with `exceptions`
   such as `{"ja": {"max_chars_per_line": 16}}`. Voices are set in each branch.
5. **Work** in all branches: `pandrator_preview_translation_project_operation` with `action`
   `translate`, `generate`, `export` or `refresh_outputs`, then
   `pandrator_execute_translation_project_operation` with its `preview_digest`.
   `pandrator_get_translation_project_operation` shows every language; a part that waits for you
   needs its batches done by hand. With `project_id` instead of `operation_id` it lists what you
   began there before. `refresh_outputs` with `subtitles` alone makes no speech. What failed goes
   into `pandrator_retry_translation_project_operation_preview`, after `translation_moved` a new
   preview with the current translation IDs;
   `pandrator_cancel_translation_project_operation` stops the rest. A branch is also a project of
   its own: correct its text and voices there, or import an approved translation into it.
6. **Files.** `pandrator_list_translation_branch_outputs` lists them for each branch. For one ZIP
   read `pandrator_get_translation_project_export_manifest` and give its digest to
   `pandrator_request_translation_project_export_bundle`.

**A language must wait for somebody's review:**
`pandrator_create_translation_branch_hold(branch_id, holder, ref, label, request_key)` stops new
translation, speech and dubs in that branch; only a subtitle export still runs.
`pandrator_list_translation_branch_holds` shows the holds and
`pandrator_release_translation_branch_hold` ends one with a note. Release a hold only when its
holder or the person says so.
