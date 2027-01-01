# Finding, making and changing voices

## Finding a voice

`pandrator_get_voice_catalog` searches the voices of the library and of the services: `language`,
`query`, `voice_category`, `pitch`, `perceived_age`, `accent`, `use_case`, `service_id`, `model`.
`ready_only=true` keeps only voices whose service has just said that it is ready; leave it out if
that gives none. Each voice comes with its `reference`, the models it works with and, where there is
one, a sample to download (`safe_artifact_id`).
`view="full"` adds the profile. That a model speaks a language does not say that a voice has its
accent.

`pandrator_audition_voice(service_id, model, voice, text, language)` lets a voice speak up to 1,000
characters. Use the person's own text and the same passage for each voice, and let the person
listen. A cloud service charges for it, so agree on the number.

Groups help with a cast or a shortlist: `pandrator_list_voice_collections`,
`pandrator_create_voice_collection`, `pandrator_update_voice_collection`.
`pandrator_update_voice_metadata` changes the notes on a voice of the library,
`pandrator_update_catalog_voice_metadata` those on a service's voice. A `profile` you send replaces
the old one. Write into it only what was heard or said, not what was wished for.

## Making a voice from a description

`pandrator_get_voice_capabilities(service_id)` says which models can design. The model that designs
may be another than the one that reads the book.

1. `pandrator_audition_voice` with `generation_prompt` (the description) and without `voice`. One
   call makes one try.
2. The person listens and chooses. Check that the words spoken are exactly the text.
3. `pandrator_create_voice(name, language)`
4. `pandrator_setup_designed_voice(voice_id, artifact_id, transcript, transcript_reviewed=true, service_id, expected_voice_revision)`
   makes the try the voice's sample and prepares it for the service that will read. Follow its work
   and next actions until `stage` is `ready`.

`pandrator_promote_voice_design` and `pandrator_publish_voice` are the same two steps singly. With
Gemini or Vertex `pandrator_design_google_voice` makes and saves the voice in one call; it is
charged for, and after an uncertain answer look in the catalogue before you ask for another.

## Making a voice from a recording

Have the consent of the person whose voice it is.

1. `pandrator_import_audio_reference(root_name, relative_path, target="voice_reference")`
2. `pandrator_create_voice(name, language)`
3. `pandrator_import_voice_reference(voice_id, artifact_id, expected_voice_revision)`;
   `start_seconds` and `end_seconds` cut it.
4. The words: `pandrator_transcribe_voice_sample` proposes them, `pandrator_get_voice_samples` shows
   them, and `pandrator_review_voice_transcript` confirms them once somebody has compared them with
   the recording. Models that clone need them exact.
5. `pandrator_publish_voice(voice_id, service_id, expected_revision)` makes it ready for that
   service. With a cloud service the recording leaves this computer. `pandrator_unpublish_voice`
   deletes the copy there.

The library's voices belong to no project: a cast names them (`multivoice-audiobooks`).

## A voice after the recording

In a project with several voices, change the cast with `pandrator_update_generation_controls`, then:

1. `pandrator_preview_recast(session_id)` shows who has a changed voice and how many blocks will be
   made again (`generate_count`). `selector_keys` chooses roles, such as `["narrator"]`;
   `force=true` records them again also without a change; `include_missing=true` adds blocks without
   a recording. `blocked_reason` says what stands in the way.
2. `pandrator_recast_voices` with the same arguments and `expected_selection_hash`. Follow its job
   with `pandrator_get_work`, and export its run.

To go back: `pandrator_preview_undo_recast(generation_run_id)`, then `pandrator_undo_recast` with
its `selection_hash` as `expected_selection_hash`. For a single file from before the change, plan
the export (`pandrator_plan_workflow`) with that run and `audio_version_side="before"`.

With one voice, choose the new one with `pandrator_configure_tts` and call
`pandrator_generate_speech_plan(stale_only=true)`: it makes the blocks whose voice is another now.
For one block, set `voice` or `voice_id` with `pandrator_update_generation_segments`.
