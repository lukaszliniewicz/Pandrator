# Audiobooks

## From the text to the file

Calls that write also take an `idempotency_key`; what holds for all tools is in `overview`.

1. `pandrator_create_session(name, workflow_kind="audiobook", source_language="en")`
2. `pandrator_browse_local_sources(root_name)`: find the book.
3. `pandrator_import_local_source(session_id, root_name, relative_path, expected_session_revision=1)`
4. `pandrator_get_voice_catalog(session_id, language="en")`: agree on a voice with the person.
5. `pandrator_configure_tts(session_id, service_id, model, voice, expected_revision=0)`, with the
   IDs from the voice's `reference` or `compatibility`.
6. `pandrator_plan_workflow(session_id, target_stage="generate_audio")`
7. `pandrator_execute_workflow_plan(plan_id, plan_digest, accepted_confirmations)`
8. `pandrator_get_work(work_id, wait_seconds=45)` until it succeeded. Its next action has the
   `generation_run_id`.
9. `pandrator_plan_workflow(session_id, target_stage="export", generation_run_id, export_mode="audio")`,
   then steps 7 and 8 again.
10. `pandrator_download_artifact(artifact_id)`

## If something is different

**The text is in the chat:** `pandrator_create_text_source` takes the place of steps 2 and 3.

**It should be MP3, or have a title and a cover:** a book becomes one M4B with chapters. Change
`format` (`m4b`, `mp3`, `opus`, `flac`, `wav`), `title`, `artist`, `album` or `cover_artifact_id` in
section `output` with `pandrator_patch_session_settings` before step 9.

**It should be a video that shows the text:** plan the export with `export_mode="video_book"`.

**There are several voices:** read `multivoice-audiobooks` before step 6.

**Sounds or music belong in it:** read `sounds`.

**The person wants to see the text before it is spoken:** plan and execute
`target_stage="clean_source"`, then `target_stage="prepare_text"`. Then review the blocks as
described below and voice them with `pandrator_generate_speech_plan`.

**Something is missing from a PDF or EPUB:** cleaning leaves out page headers, contents lists and
the like. `pandrator_source_left_out(action="list", session_id, artifact_id)` shows them by reason;
`artifact_id` is the project's `clean_text` (`pandrator_list_artifacts(role="clean_text")`).
`action="put_back"` with `entry_ids` or a `reason` makes a new cleaned text. Then plan again.

**Footnotes should be read, or a scan has no text:** section `source_cleaning` has
`remove_footnotes`, `filter_citations`, `pdf_ocr_mode` (`auto`, `off`, `force`), `pdf_ocr_language`
and what becomes of tables and pictures. Set it before the text is cleaned, or plan again with
`rerun_stages=["clean_source"]`.

**The book is a plain text:** titles like "Chapter 3", "Kapitel 1: Der See" or "Epilogue" on a line
of their own become chapters; the cleaning lists them as `chapters` in its report. For others put a
line that begins with `[[Chapter]]`, followed by the title, where each one starts
(`pandrator_create_text_source` takes them too); a text with such lines gets no others.

**The chapters are cut wrongly, or a PDF needs an editor's eye:** clean it yourself with
`pandrator_create_source_cleaning_dispatch_run`; in the phase `chapter_marking` you mark and unmark
chapters. It works for PDF and EPUB. `durable-work` says how batches go.

**One passage is wrong:** find it with
`pandrator_list_generation_segments(session_id, search="some of its words")`; `text_field="spoken"`
searches in the spoken form, where numbers are written out. Change it with
`pandrator_update_generation_segments`, then follow its next action,
`pandrator_regenerate_segments`, which voices only the changed blocks. Wait with
`pandrator_get_generation_operation(generation_operation_id, wait_seconds=45)` and export the run it
names; the other recordings are in that run too.

**The text has a mistake and the recording is right:** send the corrected `text` together with
`optimized_text`, the words as they were spoken. The recording stays.

**A recording is bad although the text is right:** `pandrator_regenerate_segments` makes another
take. List the block with `fields=["takes"]` to see all of them, and choose with
`pandrator_select_take`. Export with `current_recordings=true` in place of `generation_run_id`.

**A name is said wrongly:** for one place, set `optimized_text` in
`pandrator_update_generation_segments`; it changes what is spoken and leaves the text. For the whole
book:

1. `pandrator_create_pronunciation(source_form, phonetic, language, scope="session", session_id)`.
   It has no idempotency key: after a lost answer look with `pandrator_list_pronunciations` first.
   `pandrator_update_pronunciation` and `pandrator_delete_pronunciation` change an entry.
2. `pandrator_prepare_speech_plan(session_id, expected_revision, source_artifact_id, expected_plan_revision_id)`,
   with `current_input` and `active_revision_id` from `pandrator_get_speech_plan_status`.
3. `pandrator_generate_speech_plan(session_id, speech_plan_revision_id, stale_only=true)` voices
   only the blocks that changed.

**The text should be rewritten for speaking** (numbers, abbreviations, foreign words): do it
yourself with `pandrator_create_speech_optimization_dispatch_run`, or let the configured model do it
in the stage `optimize_tts`. `pandrator_configure_speech_optimization` switches it: `document`
before the blocks are made, `inline` while speech is made, or `off`. Use one of them. The written
text stays as it is. After your own run, look in `pandrator_get_workflow_inputs` whether speech
reads its `tts_optimized`; if not, choose it with
`pandrator_select_workflow_input(consumer="generation", role="tts_optimized")`.

**The pauses are wrong:** section `audio` holds them: `sentence_silence_ms` (250),
`paragraph_silence_ms` (700), `chapter_silence_ms` (3000, before a chapter title) and
`chapter_title_silence_ms` (1750, after it). The longest that applies wins. For one block set
`silence_after_ms` (0 to 60000) with `pandrator_update_generation_segments`;
`clear_silence_after=true` takes it away. Recordings stay: export with `current_recordings=true`.

**A block is cut in the wrong place:** `pandrator_revise_speech_block_plan` splits (`segment_id`,
`cursor` as the character position in the text, `text_layer`), merges two neighbours, or restores an
earlier revision. `pandrator_revise_speech_block_plan_batch` does up to 50 splits and merges and
finds a place by its words. To cut a stretch anew use `action="resegment"` with up to 100
neighbouring `segment_ids` and `max_chars` (40 to 4000) or `boundaries`, without chapter titles.
That gives a draft: look at it, then adopt it with `action="restore"` and its `target_revision_id`.
Blocks that were cut or joined need new recordings.

## Reviewing the speech plan

`pandrator_list_generation_segments(session_id, view="review", doubtful_only=true)` lists the blocks
that need a look: cut inside a sentence, a long pause inside, very short. Without `doubtful_only` it
shows all, with their pauses and why each begins where it does. Record the review with
`pandrator_review_speech_plan`, using `active_revision_id` and `content_signature` from
`pandrator_get_speech_plan_status`; an edit afterwards undoes it.
`pandrator_list_speech_plan_revisions` shows the earlier plans.

An edit of up to 100 blocks succeeds or fails as a whole. `removed=true` leaves a block out of the
speech, `removed=false` brings it back. A plan that was reviewed or voiced is not changed: the edit
goes to a new revision, and edited blocks have new IDs (`previous_segment_id` names the old ones).
Blocks with written speakers or directions refuse a change of wording that breaks them; see
`generation-controls`.

`pandrator_prepare_speech_plan` keeps every block whose content is the same, with its recordings,
and counts them in `audio_reuse`.
