# Work, batches and failures

## Following work

A tool that starts something long answers with a work ID.
`pandrator_get_work(work_id, wait_seconds=45)` waits for it and reports `state`: `queued`,
`running`, `waiting`, `succeeded`, `failed` or `cancelled`. `pandrator_list_work` finds work you
have lost, by `session_id`, `kinds` and `states`. Work of the Manager has
`work_type="manager_operation"`.

Speech that was started with `pandrator_generate_speech_plan` or `pandrator_regenerate_segments` has
a `generation_operation_id`: follow it with `pandrator_get_generation_operation`, from the
preparation to the last recording. At the end `coverage.export_ready` says whether every block has
audio, and `result_generation_run_id` which run to export. `pandrator_get_generation_run_coverage`
says the same of any run. The work of a workflow plan is followed with `pandrator_get_work`.

`pandrator_cancel_work(work_id)` asks for a stop, which can take a moment; for speech `work_id` is
the `generation_operation_id`. Ask once, then wait for the end.

## Why it waits

Queued work says why in `queue.reason`, and names in `blocked_by` the work before it:

- `session_busy`: other work in the same project runs. One project does one thing at a time.
- `resource_busy`: the graphics card or a speech service is in use.
- `worker_busy`: other projects come first. If it is first (`position` 1), nothing is named and
  nothing runs, there may be no worker: tell the person.
- `scheduled`: it tries again at `available_at`.

Waiting is normal. Do not cancel and send it again. `storage_pressure` means that the disk is too
full: the work stays and looks again each minute. Tell the person how much is missing, and delete
nothing by yourself.

Speech that runs may have `retry` (a service refuses for the moment; it goes on by itself) and,
after 10 blocks or two minutes, `estimate.remaining_seconds`. Before a run, the plan's
`estimated_seconds` is an upper bound, there when comparable work has been done before.

## When something fails

1. `pandrator_get_work(work_id, include_events=true)` gives the error with the newest lines of its
   log; `events_after=0` reads the log from the start.
2. Tell apart what passes by itself (network, a busy service) from what needs a decision (a wrong
   value, a changed text, a missing model, a quota).
3. Say what happened and what you propose. Finished recordings are kept: go on with
   `pandrator_generate_speech_plan(missing_only=true)`, and delete nothing to repair a job.

**An answer did not come:** `application_response_timeout` does not mean that nothing happened.
Pandrator is asked what became of the request, and `lookup` says what was found. With
`operation_outcome` `not_delivered` nothing was sent. Otherwise repeat the call with the same key
and the same arguments. Where a tool has no key, look first whether it happened. Previews that only
calculate say `safe_to_retry_read` and can be repeated. `application_unavailable` means that
Pandrator does not run: see `manager-and-recovery`.

## Batches you work on yourself

Corrections, translations, cleaning, texts for speaking, cuts and speech directions can be your own
work. Pandrator cuts the text into batches and checks what you return; it calls no language model.

1. **Create** the run: `pandrator_create_dispatch_run` (correction, translation),
   `pandrator_create_source_cleaning_dispatch_run` (PDF, EPUB),
   `pandrator_create_speech_optimization_dispatch_run` (text for speaking),
   `pandrator_create_media_edit_dispatch_run` (cuts) or `pandrator_create_performance_plan`
   (directions).
2. **Claim** a batch with `pandrator_claim_dispatch_batch(run_id, kind)`. It has the text, the rules
   and a `lease_token`.
3. **Submit** with the tool the next action names: `pandrator_submit_dispatch_batch`,
   `pandrator_submit_source_cleaning_dispatch_batch`,
   `pandrator_submit_speech_optimization_dispatch_batch`,
   `pandrator_submit_media_edit_dispatch_batch` or `pandrator_submit_performance_batch`. Go on until
   the run is complete; the last batch writes the result.

- **Reading a batch.** `batch.cue_rows` are rows under `cue_columns`, with speakers in `turns`; a
  column that is empty everywhere is left out. `batch.context` is for reading only: never return its
  items. `manifest` has the rules. Give its `manifest_hash` as `known_manifest_hash` in later claims
  only while you still have the manifest before you.
- **What to return.** Corrections: only what changes. Translations and texts for speaking: every
  item once, in order. Cleaning: a decision on every proposal, and operations of the phase you are
  in. Cuts: spans of whole captions with reasons; none is a valid answer.
- **The lease** lasts 15 minutes (`lease_seconds`). `pandrator_update_dispatch_lease` renews it, or
  releases a batch you will not finish. A refused result can be mended and sent again under the same
  lease.
- **Several at once.** `execution_mode="parallel"` with `max_parallel_batches` 2 to 8 works for
  subtitles and texts for speaking. Each worker claims with its own `idempotency_key`; finish a wave
  before the next. `context_capsule` carries names, terms and style into every batch.
- **States.** `run_preparing`: wait, then claim. `finalizing`: claim once more, which writes the
  result. `source_changed` or `finalization_conflict`: somebody changed the text and the run has
  ended; create a new one.
- **Looking back.** `pandrator_list_dispatch_runs` finds the runs of a project,
  `pandrator_get_dispatch_run` shows how far one is, `pandrator_get_dispatch_preview` reads what was
  accepted. After an interruption go on with the open run. End one you give up with
  `pandrator_terminate_dispatch_run`.

**Cleaning a PDF or EPUB** has six phases, one after the other: `metadata`, `navigation`,
`boilerplate`, `repeated_elements`, `chapter_marking` and `text_repair`. When the batch shows too
little, `pandrator_inspect_source_cleaning_dispatch_extraction` searches the whole book, and blocks
it shows may be changed. The last batch writes the project's `clean_text`. Cleaning does not abridge
or translate.
