# Speech directions, dialogue, and character voices

Audiobooks expose **One narrator / Multiple voices** and a dedicated casting
card in the workflow. In the Generation workspace, underlined speech opens a
compiler-backed voice/delivery preview by hover, focus, or tap. Select a phrase
to assign its speaker or voice, add or clear delivery directions, preview the
result, and apply the reviewed change. Existing audio stays in history.

For MCP inspection, `pandrator_preview_speech_segment` compiles the selected
speech-plan segment directly; creating a performance draft just to check casting
is unnecessary. Set `generation_run_id` for its frozen historical settings and
`include_request=true` only when debugging the provider request.

Generation defaults, the session's character dictionary and cast, and
block-level direction review remain separate from the spoken transcript.
Dialogue recognition lives in **Optimize text for speech → Timing & settings**.
It can annotate the document without rewriting any spoken words. Emotional
directions and multiple voices are independent options.

## Settings origins and bounded reads

MCP regeneration defaults to `settings_source="current"`. Historical settings
require `settings_source="run"` and `settings_source_run_id`; `matching_run`
chooses the latest compatible frozen snapshot. The audio-selection
`generation_run_id` is separate. Receipts identify both origins, so editing a
direction and regenerating does not accidentally keep an old setting snapshot.

List runs with `view="compact"` and optionally a specific `generation_run_id`.
`pandrator_list_performance_plans` defaults to `view="summary"`,
`include_units=false`; read one plan's units explicitly with
`pandrator_get_performance_plan` (`view="annotations"`, `include_units=true`,
bounded `segment_ids`). For all units of a long plan, repeat the call with
`offset` raised by `limit` until it reaches `filtered_total`. Annotations provide
one speech-text field and compact
spans/events; `full` retains XML and snapshots. Segment fields are an enum shared
by contract with OpenAPI; invalid projections return allowed and invalid fields.
Historical segment reads expose `effective_take` with the actual originating
run, artifact and hash, including audio reused from earlier runs. They do not
substitute current audio when that selection is unavailable.

## Character identity and casting

A character has a stable ID, display name, aliases, notes, voice category
(`male`, `female`, `androgynous`, or `unspecified`), review status, and lock.
Recognition can propose new entries; it does not replace accepted or locked
entries. Names and aliases resolve to a unique ID. Ambiguous names must be
resolved explicitly. Dictionaries belong to a session rather than a global
list of same-named people.

Casting assigns provider voices or published managed references separately
from those identities. Stable voice descriptions are available for models
whose capabilities support voice design. Voice categories can also be edited
in the Voice Library. A category is metadata, not a provider voice ID.

Voice selection uses the first applicable assignment:

1. An explicit selected-take voice override.
2. A speech block's managed voice ID or provider voice override.
3. An explicit XML span voice.
4. The named character's cast voice.
5. A source speaker's cast voice.
6. A dialogue category default.
7. The narrator cast voice.
8. The session voice.

Selected-take and block voice overrides apply to the entire block, including
narrator spans, and remain active when casting is disabled. Split a block at
speaker transitions before assigning a single block voice, or leave its voice
unset to use internal XML and casting. Managed overrides must be published or
linked to the run's provider. Generation freezes these bindings for the run.

An explicit `<narrator>` bypasses source-speaker and dialogue-category
assignments. Preview lists the resolved voices and fallbacks. All parts in a
run use the selected service and model; a binding qualified for a different
service/model fails validation rather than changing the run's provider.

## Compact speech XML

For the spoken text `He said, “Bah!” Then left.`, an annotation might be:

```xml
<segment id="SEGMENT_ID" boundary_after="paragraph">He said, <speaker ref="c-scrooge"><em>cross</em>“Bah!”</speaker> Then left.</segment>
```

`SEGMENT_ID` must be the exact ID supplied by the current stage. Passive speech
optimization uses numeric unit IDs; speech-direction plans use generation
segment IDs. Pandrator remaps validated IDs when importing annotations into a
new plan. `c-scrooge` must exist in the session dictionary or be proposed in the
same accepted speech-optimization response.

| Element | Purpose |
| --- | --- |
| `<segment id="…">` | One integral speech unit; optional `boundary_after`. |
| `<dialogue>…</dialogue>` | Dialogue with or without a known speaker. |
| `<speaker ref="…">…</speaker>` | A stable dictionary identity; implies dialogue. |
| `<speaker n="Scrooge" g="male">…</speaker>` | Resolve a known name/alias; canonical output uses `ref`. |
| `<speaker g="female">…</speaker>` | Category-only dialogue; no invented character identity. |
| `<narrator>…</narrator>` | Explicit narration, including an aside inside dialogue. |
| `<span voice="PROVIDER_VOICE">…</span>` | An explicit voice for a phrase. `speaker` and `narrator` also accept `voice`. |
| `<ins>Read gently.</ins>` | Nonspoken instruction for its containing scope. |
| `<em>happy</em>` | Nonspoken emotion for its containing scope. |
| `<pace>slower</pace>` | `natural`, `slower`, or `brisk`. |
| `<cadence>questioning</cadence>` | `continuing`, `concluding`, `questioning`, or `contrast`. |
| `<emphasis>moderate</emphasis>` | `light`, `moderate`, or `strong`. |
| `<event kind="pause" duration_ms="200"/>` | Nonspoken event at that position. |

Other event kinds are `laugh`, `chuckle`, `sigh`, `inhale`, `exhale`, `cough`,
`gasp`, and `clear_throat`. Vocalizations require the corresponding generation
option and model support. Boundaries are `continuation`, `dialogue_turn`,
`paragraph`, `scene`, or `chapter`.

Controls apply to the whole containing scope, wherever the metadata element
appears in that scope. Put a control inside `<span>` to target a phrase.
Instructions inherit; more specific structured delivery values override their
enclosing values. `ref` and `n` are mutually exclusive. A category-only speaker
needs a category other than `unspecified`; unknown identity can simply use
`<dialogue>`.

The extracted transcript must exactly match accepted speech text, including
spaces and quotation marks. Do not pretty-print mixed-content XML: indentation
would add spoken whitespace. Escape literal `&` and `<`. Unsupported elements,
attributes, declarations, custom entities, namespaces, malformed nesting, excessive
depth, and grapheme-splitting boundaries are rejected. XML is limited to
256 KiB, 2,048 elements, and 24 nesting levels per unit.

The provider receives a compiled request, never this XML verbatim. **Preview
model request** shows supported, approximated, and unsupported directions and
the exact compiled input. A successful compilation does not guarantee that a
speech model will obey every direction.

Preview also reports live model availability, the source artifact and revision,
and the effective assembly pause. Compilation success does not mean a model
is installed or that its performance has been heard. Qwen CustomVoice requires
built-in speakers; it cannot use a cloned cast reference.

## Long-form and timed generation

Long-form generation keeps a dialogue exchange integral. `dialogue_turn` uses
the sentence pause; `continuation` avoids an added paragraph pause. Explicit
paragraph/scene/chapter boundaries use the configured paragraph pause; the
chapter pauses described below can raise it.

A run freezes which boundary each block ends on, not the pause lengths. Those
come from the current audio settings and are frozen with each assembly.
Punctuation-only spans stay in the accepted text but are folded into a nearby
speakable request, so a closing quote does not become its own narrator take.

A timed annotated cue retains its source timing envelope. Internal voice
changes do not fabricate subtitle timestamps or create additional visible
segments. Very large integral units can still exceed a provider's request
limit and need an explicit editorial change.

Casting renders internal voice parts into one logical take.
`audio.in_segment_voice_change_silence_ms` adds 100 ms by default when the
resolved voice changes inside a segment. Use 50 ms for a tighter join or zero
to disable it; natural silence already in the audio remains. The separate
`audio.voice_change_silence_ms` is a minimum between segments, disabled by
default. Structural pauses and explicit segment overrides take priority.
`audio.chapter_silence_ms` (default 3000) is the pause before a chapter
heading, applied after the block before a chapter marker and after a block
marked `boundary_after="chapter"`; `audio.chapter_title_silence_ms` (default
1750) is the pause after the spoken chapter title, after a chapter marker
block. A project made before these settings
existed has neither pause until it is set in the project or in the workspace defaults.
At a chapter break the longest applicable pause wins, including the
voice-change minimum, and a manually set segment pause overrides it. A chapter
marker block whose own markup ends with `boundary_after="chapter"` gets the
chapter title pause after it, not the chapter pause, which already
falls before the title; when another chapter marker follows it (a part title,
then a chapter title), it gets the chapter pause that falls before that next
title. The same markup on any other block gets the chapter pause. A manual pause
is set with `silence_after_ms` (0 to 60000 ms; larger values are refused). To
clear it so these rules apply again, send `clear_silence_after=true` on
`pandrator_update_generation_segment`, or `clear_silence_after: true` inside a
`changes` object of `pandrator_update_generation_segments`. In that `changes`
object an explicit `silence_after_ms: null` also clears it; in the
single-segment tool null leaves the pause as it is. The flag with a pause value
is refused. A run keeps only which boundary each block ends on; assembling it, and
the playlist with it chosen, take every pause length from the current audio
settings, so a pause change needs a new assembly, not new takes. One exception:
a run of selected blocks that started with `audio.voice_change_silence_ms` at 0
does not know the voices of the cast blocks it kept, so raising that minimum
later adds no pause beside them. A new run does.
Fixed subtitle timing receives no added pause. Saved takes and resumed runs
retain their original pacing; changing an internal gap requires a new take in
a new generation run.

A failed or canceled part cannot publish a partial segment take. Run snapshots
pin accepted annotations, identities, and casting. A new run uses current reviewed
settings. Audio reuse compares effective requests and voice references so
renaming a character or editing notes does not require new audio.

## Passive MCP workflow

For a direct edit, use `pandrator_preview_speech_selection` with the current
`revision_id`, `segment_id`, `expected_segment_revision`, and half-open `start`
and `end` offsets in Unicode codepoints. Select `0` through the codepoint length
for a whole segment, or a smaller range for a phrase. Pass a partial `delivery`
object (`instruction`, `emotion`, `pace`, `cadence`, `emphasis`) and optional
speaker/voice changes. Omitted fields stay unchanged; explicit `null` clears a
voice or delivery field. Inspect the preview, then send the same edit through
`pandrator_apply_speech_selection` with its `expected_preview_revision` and a
fresh idempotency key. Stale previews and locked directions are rejected; set
`unlock_locked` only when deliberately changing a lock. Enable casting or
performance explicitly if the edited directions should affect generation.

Use `pandrator_configure_tts` to automate model-specific defaults, including
style instructions, vocalization permission, and preceding/following context.
These settings require the selected model's advertised capabilities. Inspect
each compiled request part: a multivoice segment can have separate instructions
and provider options for each part.

The existing `performance` tool names remain stable for client compatibility;
the UI calls the stage **Speakers & delivery**.

1. Inspect `pandrator_get_generation_controls` and
   `pandrator_get_voice_catalog`. Update identities/casting with
   `pandrator_update_generation_controls`, supplying `expected_revision` and
   an idempotency key. Omitted sections remain unchanged; supplied character
   lists and cast objects replace their respective sections. Explicit
   `cast.narrator: null` clears the narrator assignment. Locked entries require
   explicit `unlock_ids` before editing. Use
   `pandrator_update_voice_metadata` with `expected_revision` and
   `changes.voice_category` to edit a managed voice's category.
2. Create `pandrator_create_speech_optimization_dispatch_run` with
   `annotation_mode: "dialogue"` or `"speakers"`. Set `annotation_only: true`
   to retain every spoken word. Claim, renew, or release work through the
   corresponding `pandrator_*_speech_optimization_dispatch_batch` tools.
3. Submit each actionable unit once and in order using
   `pandrator_submit_speech_optimization_dispatch_batch`. Supply
   `result: {"kind":"speech_optimization","items":[{"unit_id":1,"speech_xml":"…"}]}`.
   A duplicate `text` field is unnecessary. Put `character_proposals` beside
   `result`, using stable IDs, names, aliases, categories, and notes. Claims
   include the current dictionary and markup contract. Validation and proposal
   merging are atomic; expired leases must be reclaimed. Authored words,
   voices, directions, events, and boundaries cannot be silently discarded.
4. Review the resulting artifact and prepare its speech plan. If delivery
   analysis is wanted, create `pandrator_create_performance_plan` with
   `mode: "passive"`, `annotation_format: "xml"`, and the current
   `expected_plan_revision_id`. Claim and submit through
   `pandrator_claim_performance_batch` and
   `pandrator_submit_performance_batch`. Those submissions may add delivery
   intent while preserving the supplied transcript and speaker structure.
5. Inspect/filter with `pandrator_get_performance_plan`, manually edit or lock
   with `pandrator_edit_performance_plan`, and compile without audio with
   `pandrator_preview_performance_plan`. Preview accepts unsaved XML and
   direction/casting/context overrides. Adopt the saved version through
   `pandrator_adopt_performance_plan` when reviewed.

Creating passive runs, claiming/submitting markup, editing the dictionary,
previewing, and adopting do not invoke an LLM or synthesize audio. Generation
is a separate action. The configured-model analysis endpoints remain available
for users who explicitly choose them. Existing pSSML drafts remain readable
and editable alongside XML drafts.

### Choosing an audio.cpp model

Use `pandrator_get_audio_cpp_catalogue` to browse the versioned upstream inventory
before choosing a package. Start with `recommended_only=true`; narrow by language,
capability, task category or `commercial_use`. Use the returned `next_offset` to
page through results. A list gives one line for each model; `detail="full"` with a
`family` or `query` gives every field of at most eight models. This tool performs no
download or activation.

Catalogue membership is separate from installation and the live server's model
list. Check `package_availability`, model licence, reference audio/transcript
requirements and `pandrator_features`. Unknown licences remain unverified.
Upstream capabilities describe the native model; Pandrator request support does
not certify acoustic quality, timing or successful synthesis on this host.

The current installer exposes digest-verified speech packages. Non-speech tasks,
explicit editing variants, gated/unresolved downloads and unsupported package
layouts remain visible for discovery. Speech editing is not implemented. Use the
Manager model plan/apply workflow to install packages, then refresh the live TTS
catalogue before selecting the model for a session. Manager status can include a
truncated convenience model list; the catalogue tool is the complete paginated
view.

Directions are model-specific. Qwen Base does not accept natural-language
performance directions; CustomVoice 1.7B and VoiceDesign do. Turbo uses
`max_new_tokens`, not `max_tokens`. FireRed Instruct chooses voice design when no
reference is supplied; its cloning route uses the instruction slot for the
reference transcript, so additional delivery directions are reported unsupported.
Supertonic has no verified vocal-event syntax in audio.cpp 0.9.1. Never insert
invented tags or pass editing/path/reference controls through scalar tuning.

Support components and non-model request selectors are excluded from the model
catalogue; service routing retains its required selectors. `request_aliases`
groups verified names under one canonical model. AuK needs manual conditioning
and VAE setup; Irodori Anime remains unverified and is excluded from speech
choices. Inspect `expressive_capabilities` for the exact route and reference mode,
separately from `upstream_features`. Native multi-speaker input is not implemented;
Pandrator assembles separately generated cast parts.

### Editing selected speech

Read `pandrator_get_speech_selection_context` with the current plan revision,
segment revision and selected text range. It returns the XML action reference,
flags, inherited delivery, model capabilities and resolved voices. Preview with
`pandrator_preview_speech_selection`, then apply with
`pandrator_apply_speech_selection`, the returned preview revision and an idempotency
key. Character delivery defaults are available in generation controls.

Field edits accept narrator, character or category-only dialogue, a voice override,
delivery and `vocal_event: {kind, position: before|after, duration_ms?}`. Pause
duration is 50–5000 ms and remains a model hint; other events cannot have a
duration. At a cast boundary, after belongs to the preceding voice and before to
the following voice. XML uses `affinity="previous|following"`. A `speech_xml` edit
is mutually exclusive with field/cue edits. Omitted fields remain unchanged;
explicit null clears only schema-permitted fields.

Unsupported annotations stay saved and are reported without reaching the
provider. Use `enable_performance`, `enable_casting` and `enable_vocalizations`
only when the user wants those switches enabled. A whole-voice description is
distinct from phrase delivery; it cannot promise stable identity across requests.

For several edits, preview `pandrator_preview_speech_selection_batch`, then apply
the same changes with `pandrator_apply_speech_selection_batch`, its preview token,
and one idempotency key. Up to 100 actions use original speech-text code-point
offsets and pinned revisions. The batch validates all actions, rejects ambiguous
overlaps, creates and adopts one plan, and preserves subtitle timing, display
words, sound anchors and take history. It compiles affected segments once with
shared plan/context reads. Explicit enable flags and protected-direction unlocks
retain the single-selection semantics; applying does not generate audio.
