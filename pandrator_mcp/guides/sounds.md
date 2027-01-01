# Sounds and music

Sounds are audio files that are placed in the narration. They are not the laughs and sighs of a
voice; those are in `generation-controls`.

1. `pandrator_sound_library(action="list", query="rain")`: is there one already?
2. `pandrator_generate_sound(prompt, kind="sound", duration_seconds)`, if there is none; then
   `pandrator_get_work`.
3. `pandrator_edit_sound_library(action="save", candidate_id, name)`: keep the one the person likes.
   `pandrator_sound_library(action="get", item_id)` shows its `variant_id`.
4. `pandrator_project_sounds(action="get", session_id)`: the revision, 0 before the first sound.
5. `pandrator_edit_project_sounds(action="add", session_id, expected_revision, variant_id, anchor)`
6. `pandrator_edit_project_sounds(action="resolve", session_id, expected_revision)` for sounds
   placed at words; then `pandrator_get_work`.
7. Plan the export; it mixes the sounds in.

## Making a sound

`pandrator_sound_catalogue(kind="music")` lists the models with their limits, languages and whether
they are installed; with `model_id` it explains one model's `parameters`. Pass only what is listed
there. Models that sing take `lyrics`, some need them. Everything is made on this computer, on the
processor unless you name a `backend` the model has, and can take minutes. The first use fetches the
model.

`candidate_count` (up to 8) gives several tries at once. Without a `seed` each new request sounds
different; the same `seed` gives the same again. Tries that are not saved are lost in time: save
them, or throw them away with `action="discard"`. With `item_id` and `expected_revision` a try is
saved as another variant of a sound; places that use the old variant keep it.

A file from an approved folder comes in with `pandrator_import_audio_reference(target="sound")` and
is then saved in the same way.

## Placing it

`anchor` says where:

- `{"kind": "before_segment", "segment_id": "…"}` or `after_segment`: at a block. The simplest, and
  it needs no step 6.
- `{"kind": "after_word", "segment_id": "…", "quote": "the door", "occurrence": 1}`: right after
  these words, as they are spoken. `next_pause` waits for the next pause after them.
- `{"kind": "source_time", "time_seconds": 12.5}`: only in voiceovers.

Never work out a time from the length of the text.

`playback.mode` is `insert` in books: the speech stops for the sound, and what follows moves back.
For music under the voice say `overlay`, with a lower `gain_db`, `fade_in_ms` and `fade_out_ms`.
Voiceovers have only `overlay`. Placing or changing a sound needs no new speech.

Step 6 handles up to 20 places in one job. If `remaining_count` is not 0, read the revision again
and repeat. `no_safe_quiet_gap` means that there is no pause at that place and the sound is not in
yet: tell the person, and offer another place or `overlay`. After new speech or a new plan resolve
again.

## Listening and leaving out

`pandrator_edit_project_sounds(action="render", base_artifact_id)` mixes without an export, and
`pandrator_project_sounds(action="status")` says whether the mix is ready. The speech without sounds
stays as a file of its own. A sound whose place is not found stops the export; leave it out with
`action="update"` and `included=false`, or leave out all with `include_sounds=false` in section
`output`. `action="restore"` with a `source_plan_id` goes back to an earlier arrangement,
`action="remove"` takes one sound out.
