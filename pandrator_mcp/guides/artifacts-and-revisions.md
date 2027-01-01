# Files, versions and deletion

Every result is an artifact with an ID, a role and a state. A new result does not replace the old
one: each stage has one chosen version, and later stages read it. `pandrator_get_workflow` shows
what is chosen. `pandrator_list_artifacts` finds files by `session_id`, `role` or `kind`; go on with
`next_offset`. Recordings of single blocks come only with `role="generation_take"`. Choosing an
older version of an early stage can clear the choices after it.

`pandrator_download_artifact` puts a file into the approved output folder. It never overwrites: a
file with other content gets another name. Without an output folder the person has to set one where
the MCP server runs.

## Which recordings an export uses

Say it in `pandrator_plan_workflow(session_id, target_stage="export")`:

- `generation_run_id`: what this run recorded, with the blocks it kept from before.
  `pandrator_list_generation_runs` lists the runs; after a timing repair take
  `result_generation_run_id`.
- `current_recordings=true`: the recording chosen now for each block, whichever run made it.

The plan makes the whole audio by itself. `pandrator_assemble_generation_run` makes it without an
export. In the plan, `export_audio.status` says what will be used:

- `chosen_run`: the run you named. If `output_generation_run_id` is set, that run has the audio:
  name it when `output_run_exportable` is true. If `repaired_generation_run_id` is set, that is the
  version with the timing repaired; use it unless the person wants the first.
- `will_be_made`: the export makes the audio first. `named`: there is one that fits. If its
  `assembly_id` is null, start no other assembly before the export has run.
- `ambiguous`: choose one of `candidates` whose `run_exportable` is true and plan again with its
  `generation_run_id` and, where it has one, `audio_version_side`: `before` or `after` a change of
  voices. For the others read `run_status`: wait for a run that is under way (a `paused` one the
  person resumes in Pandrator), finish a `partial` one, or name `current_recordings=true`.

An export keeps the captions and recordings it was started with; later changes do not reach it.

## Comparing recordings

`pandrator_create_comparison_export` makes one audio file for listening: two `generation_run_ids`
and `segment_ids`, or `clips` in your order. It makes no speech and changes no choice.

## Copies and deletion

`pandrator_fork_session` starts another project from a correction or translation, with its
recording.

- `pandrator_trash_session` puts a project into the trash; `pandrator_restore_session` brings it
  back. `pandrator_list_sessions(include_trashed=true)` shows it.
- For good: `pandrator_preview_session_deletion`, wait, read
  `pandrator_get_session_purge_inspection`. Only if `can_purge` is true and the person has said yes,
  call `pandrator_delete_session_permanently` with its revision and `impact_token`. It cannot be
  undone, nor stopped once it has begun.
- `pandrator_get_session_trash_policy` and `pandrator_update_session_trash_policy`: how many days
  the trash keeps a project (`days=null`: for ever).
- `pandrator_delete_output` removes one file for good, without a way back. What is in use is
  protected. Ask the person first.

Trash, restore and `pandrator_delete_output` have no idempotency key: after a lost answer look what
is there. Stopping work never means deleting a project.
