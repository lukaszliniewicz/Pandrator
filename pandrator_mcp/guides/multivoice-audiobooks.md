# Audiobooks with several voices

First find out who speaks, then choose voices, then make the speech. The words stay as they are.

1. Create the project and bring in the book (`audiobooks`, steps 1 to 3). Choose service, model and
   the narrator's voice with `pandrator_configure_tts`.
2. `pandrator_get_voice_setup(session_id)`, then
   `pandrator_configure_voice_setup(session_id, mode="multi_voice", expected_revision)` with its
   `configuration_revision`.
3. `pandrator_plan_workflow(session_id, target_stage="clean_source")`, execute it and wait; then the
   same with `target_stage="prepare_text"`.
4. `pandrator_create_speech_optimization_dispatch_run(session_id, annotation_mode="speakers", annotation_only=true)`
   and work through its batches (`durable-work`). It needs the `prepared_text`, not the
   `clean_text`.
5. `pandrator_get_workflow_inputs`: speech must read the new `tts_optimized`. If it does not, choose
   it with `pandrator_select_workflow_input(consumer="generation", role="tts_optimized")`. If the
   plan leaves the stage out, set
   `pandrator_configure_speech_optimization(mode="document", annotation_mode="speakers", annotation_only=true)`.
6. `pandrator_get_generation_controls(session_id)`: `characters` is the list of speakers you found.
7. Choose a voice for each with `pandrator_get_voice_catalog`, or make one (`voice-casting`).
8. `pandrator_update_generation_controls(session_id, expected_revision, cast)`.
9. `pandrator_prepare_speech_plan`, then look at a few blocks with several speakers in
   `pandrator_preview_speech_segment(session_id, revision_id, segment_id)`.
10. Make the speech and export as in `audiobooks`, steps 6 to 10.

## Finding the speakers

- For each unit return `unit_id`, `source_sha256` and `annotations`: the ranges of spoken lines
  (`start`, `end`, the end not included) with `speaker_ref`. What is between them is narration; an
  empty list means all of it is. Compute the positions from the text, do not count by eye.
- “He said” belongs to the narrator. If you do not know who speaks, leave `speaker_ref` empty; do
  not invent a person.
- Hand in new people as `character_proposals` beside `result`: `id`, `display_name`, `aliases`,
  `voice_category` and short `notes` from the text. Keep their IDs in all batches. People who were
  accepted before stay.
- Units that have marks already are returned as `speech_xml` (`generation-controls`).
- Keep a few typical lines of each person, for trying out voices.

## The cast

```json
{"narrator": {"voice_id": "…", "service": "audio_cpp", "model": "…"},
 "characters": {"c-fred": {"voice_id": "…", "service": "audio_cpp", "model": "…"}},
 "categories": {}, "source_speakers": {}}
```

`voice_id` is a voice of the library, `voice` one of the service. All need the service and model
that make the speech. The cast you send replaces the one that is there. A character without a voice
falls back to the narrator's: check every role in the preview.

Directions for how lines are spoken are a separate step after this one, and not needed for several
voices. To change a voice later, read "A voice after the recording" in `voice-casting`.
