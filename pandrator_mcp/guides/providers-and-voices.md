# Speech services, models and settings

## Choosing one

- `pandrator_get_provider_status` shows which services are set up. It never shows a key; the person
  enters keys in Pandrator.
- `pandrator_get_tts_catalog(session_id)` lists the speech services with their models. Name a
  service, a model or a `query` with `detail="full"` for everything about it. Reading asks no
  service: if the list looks old, call `pandrator_refresh_tts_catalog` once, for one `service_id`. A
  model that is missing from an incomplete list may still be there.
- `pandrator_get_voice_catalog` finds the voice (`voice-casting`).

`audio_cpp` is the recommended service on this computer. XTTS, Silero, Kokoro and Voxtral stand
beside it. Older ones are listed with `include_compatibility=true`, and `replacement_service_id`
names what follows them. Leave a project on the service it has unless the person wants another. A
cloud service is sent the text, and for cloning the recording; say so, and that it costs money.

`pandrator_configure_tts` saves `service_id`, `model`, `voice` and `language` in one call, with the
IDs exactly as the catalogue has them; a name the person says is a wish to be matched. If several
fit or none does, ask. For a voice of the library use the ID it has at that service, from its
`compatibility`. `expected_revision` is the revision of section `tts`: 0 in a new project,
afterwards from `pandrator_get_session_settings`. Changing the service clears the options of the old
one. Recordings stay until you make new ones.

## Directions and context

With `service_id`, `model` and `detail="full"` the catalogue shows `expressive_capabilities`:
`instructions` (`none`, a field or inline), `voice_design`, `event_tags` (laughs, sighs),
`semantic_context` (whether the model can read the neighbouring text) and `notes` on its limits.
They differ between models of one family: a model that clones may take no directions.
`pandrator_configure_tts` refuses what the model cannot do.

- `style_instructions`: how everything is spoken. An empty text clears it.
- `tts_context_mode` (`off`, `before`, `both`) with `performance_context_before`,
  `performance_context_after` and `performance_context_max_chars`: neighbouring text the model may
  read and does not speak.
- `performance_allow_vocalizations`: laughs, sighs and the like. Off by default.
- `elevenlabs_voice_settings`: replaces them all; `{}` goes back to the service's own.

A direction that is accepted is not always obeyed. Let the person listen to a sample
(`pandrator_audition_voice`) before a long book. Directions for single phrases are in
`generation-controls`.

In section `tts`, `audio_cpp_model_settings` holds the fine settings of local models, general ones
and one entry for each model. An entry of `null` means the model's own defaults; `{}` still takes
over the general ones.

## Models for this computer

`pandrator_get_audio_cpp_catalogue` lists what audio.cpp can run, by `language`, `capability` or
`commercial_use`; begin with `recommended_only=true`. Look at the licence, the size and whether it
needs a sample with its words. Being listed does not mean being installed. An Administrator installs
it as `manager-and-recovery` describes. Then refresh the catalogue and choose the model with
`pandrator_configure_tts`.

If speech stops with `model_acquisition_required`, a model is missing and only an Administrator may
fetch it: tell the person. If a service reports a quota or a rate limit, do not send the work again:
it retries by itself, and what is left can be finished later (`durable-work`). Do not change to
another voice or service without asking.
