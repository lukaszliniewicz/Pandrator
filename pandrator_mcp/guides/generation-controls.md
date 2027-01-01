# Who speaks, and how

Two things can be written on a text without changing its words: who speaks a phrase (the cast) and
how it is spoken (directions). Each works without the other. Directions are worth the effort only
where the chosen model takes them: see `providers-and-voices`. Keep them sparse.

## One phrase or one block

1. `pandrator_get_speech_selection_context(session_id, revision_id, segment_id, expected_segment_revision, start, end)`
   shows the speaker, the directions and what the model can do. `start` and `end` count characters
   (Unicode code points) of the spoken text; 0 to its length is the whole block.
2. `pandrator_preview_speech_selection_batch(session_id, changes)` with up to 100 changes. Each has
   the `revision_id`, `segment_id`, `expected_segment_revision`, `start` and `end`, and what shall
   change: `speaker` (`narrator`, `dialogue` or `character` with `character_id`), `voice`,
   `delivery` (`instruction`, `emotion`, `pace`, `cadence`, `emphasis`), `vocal_event`, or
   `speech_xml` in place of all these. What you leave out stays. `null` clears `voice` and
   `delivery`; a speaker goes back with `speaker="narrator"`, and a sound of the voice goes away
   with a `speech_xml` that leaves it out.
3. `pandrator_apply_speech_selection_batch` with the same changes and the
   `expected_preview_revision`. It makes no speech: follow with `pandrator_regenerate_segments`.

Set `enable_casting`, `enable_performance` or `enable_vocalizations` in a change only if the person
wants that switched on. A locked direction needs `unlock_locked=true`.
`pandrator_preview_speech_segment(session_id, revision_id, segment_id)` shows which voices and
directions one block gets, without making sound.

## Which voice speaks

The first of these that is set: a voice chosen for the take; the voice of the block; a voice written
on the phrase; the character's; the source speaker's; the one for its kind of dialogue (`male`,
`female`, `androgynous`); the narrator's; the project's. A voice on a block covers all of it, the
narrator's words in it too, even with casting switched off. A phrase marked as narrator skips the
two before the narrator's.

A run uses one service and one model. A voice in the cast that belongs to another stops the run.
Characters and cast are read with `pandrator_get_generation_controls` and written with
`pandrator_update_generation_controls`: `characters` and `cast` each replace the whole list, so send
everything that shall stay. Locked characters change only when named in `unlock_ids`.

## A plan of directions for the whole text

1. `pandrator_create_performance_plan(session_id, expected_plan_revision_id)`. `mode="passive"`: you
   write; `"llm"`: the configured model does (`pandrator_analyse_performance_plan` goes on after an
   interruption); `"manual"`: an empty one. Keep `annotation_format="xml"`, which carries the
   speakers.
2. Yours: `pandrator_claim_dispatch_batch(run_id, kind="performance", session_id)`, with the plan's
   ID as `run_id`, and `pandrator_submit_performance_batch`. The words must stay as they are.
3. Read it with `pandrator_get_performance_plan(include_units=true)`; `filter` finds what is
   unreviewed or unresolved. Change or lock with `pandrator_edit_performance_plan`.
   `pandrator_preview_performance_plan` shows what the service would be sent for one block.
4. `pandrator_adopt_performance_plan(session_id, plan_id, expected_version)`. Before that it has no
   effect.

`pandrator_list_performance_plans` shows them all. An adopted plan is changed through a copy.

**After an edit of the text** the adopted plan is judged block by block. A small change of wording
keeps the directions. One that touches the edge of a spoken line, a quotation mark or the place
beside an event does not, nor does another speaker or language. `review_segments` in
`pandrator_get_performance_plan` names those blocks; a run with one of them is refused, and so is
every change of voices. Then copy the plan: `pandrator_create_performance_plan` with `copy_from_id`,
`keep_unchanged=true` and the old plan's `purpose` and `annotation_format`, which a copy does not
take over by itself. Direct the open blocks and adopt it. If a new revision has no plan at all,
`ancestor_adopted_plan` names the one to copy. `allow_without_speaker_plan=true` speaks without it,
if the person agrees.

## The markup

```xml
<segment id="ID" boundary_after="paragraph">He said, <speaker ref="c-scrooge"><em>cross</em>“Bah!”</speaker> Then left.</segment>
```

| Element | Meaning |
| --- | --- |
| `<speaker ref="c-scrooge">` | a character by ID. `<speaker n="Scrooge">` finds it by name, `<speaker g="male">` says only the kind |
| `<dialogue>`, `<narrator>` | speech of somebody unknown; narration, also within a line |
| `<span voice="…">` | a voice for a phrase; `speaker` and `narrator` take `voice` too |
| `<ins>`, `<em>` | an instruction; a feeling |
| `<pace>` | `natural`, `slower`, `brisk` |
| `<cadence>` | `continuing`, `concluding`, `questioning`, `contrast` |
| `<emphasis>` | `light`, `moderate`, `strong` |
| `<event kind="pause" duration_ms="200"/>` | `pause`, `laugh`, `chuckle`, `sigh`, `inhale`, `exhale`, `cough`, `gasp`, `clear_throat` |

`boundary_after` is `continuation`, `dialogue_turn`, `paragraph`, `scene` or `chapter`. A direction
holds for the element that contains it. `ID` is the one the batch gave: the `unit_id` when you
prepare a text, the block's ID in a plan of directions. Without the marks the text must be exactly
the accepted one, spaces and quotation marks included: do not indent. Write `&amp;` and `&lt;`.
Sounds other than pauses are off until they are allowed and need a model that makes them. What a
model cannot do stays saved and is reported. Never write a service's own tags into the text.

## With the settings of an earlier run

`pandrator_regenerate_segments` and `pandrator_generate_speech_plan` use the settings of today.
`settings_source="run"` with `settings_source_run_id` repeats those of one run,
`settings_source="matching_run"` those of the latest that fits; `settings_source_diff` names what
differs. `generation_run_id` is something else: the recordings to start from.

When the voice changes within a block there is a pause of 100 ms
(`in_segment_voice_change_silence_ms` in section `audio`); a change needs new recordings. The other
pauses are in `audiobooks`.
