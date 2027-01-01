# Correction and translation

Pandrator supports four complementary language-work paths. The best choice is
the least complicated one that produces a result you can review.

| Method | Model call made by Pandrator? | Best for | Important limit |
| --- | --- | --- | --- |
| Manual review | No | Precise final editing and sensitive text | Slow for a large first pass |
| Configured LLM | Yes | Context-aware correction or translation using a local or cloud provider | Requires a working provider configuration and may send text remotely |
| DeepL | Yes | Direct translation through a dedicated translation API | LLM instructions, reasoning, and batch context do not apply |
| Passive dispatch | No | Using the capable model already running in an MCP host | The host must actively claim and submit batches |

These methods produce reviewable revisions. They do not overwrite the original
transcription or silently change text used by an already generated take.

## Correction is not translation

Correction operates in the input track's language. It can edit, delete, merge,
or split cues while preserving or deriving their timing. Translation produces
one target-language item for every actionable source cue and retains lineage
to the selected source revision.

Correct obvious recognition mistakes before translation so they are not
carried into the target language. If a translation later needs stylistic or
terminological cleanup, correct the translation artifact itself. The result is
a new translation revision in the same target language—not a source-language
correction track.

## Shared quality controls

Configured LLM work and passive dispatch share the quality-oriented batch and
editorial model:

- semantic batches stop at both a character and cue limit;
- processing is sequential by default so accepted output and glossary choices
  can flow into the next batch;
- bounded previous-output and following-source context protects boundaries;
- a deletion policy can forbid cue removal;
- explicit instructions are appended to the built-in task contract;
- stable source-revision cue IDs prevent batch-local numbering mistakes; and
- deterministic finalization handles wrapping and durable lineage.

The default is 6,000 source characters and at most 40 actionable cues per
batch, with eight previous output cues and two following source cues as
non-actionable context. Reduce batch size before removing continuity context
when quality matters more than latency.

## Timing disclosure

Timing can help a model avoid merging across a large pause or misunderstanding
an overlap, but repeating it wastes tokens. Pandrator exposes it at most once
per actionable cue:

- `full` supplies start/end time and the relevant preceding gap or overlap;
- `overlap_only` supplies only positive overlap evidence; and
- `none` supplies no timing key or timing value.

Boundary context never contains timing. Timing disclosure guides editing; it
does not hand subtitle retiming over to the model.

## Glossaries and research

Manual glossary entries are authoritative. An LLM translation can propose new
glossary additions, but it cannot silently replace the mappings you supplied.
Review consistency across batches, especially for names, titles, honorifics,
technical vocabulary, and repeated phrases.

Optional Jina research is a separate bounded grounding step. It can help
resolve uncertain names and terminology and retains a source ledger. Research
evidence is not editable subtitle text and should not be treated as proof that
the resulting translation is correct.

## LLM concurrency

Sequential execution is the quality-first default. Higher native LLM
concurrency can reduce elapsed time, but separate batches then lose some
previous accepted output and evolving glossary continuity. Passive dispatch
defaults to one batch at a time and allows 2 to 8 parallel batches on request.
Increase concurrency only after deciding that latency matters more than
cross-batch consistency.

## Parallel languages from one recording

The overview keeps source assets, transcription, recording edits and optional
correction above **Translate**. Choose a target language there to show its
translation, voices, speech plan, generation and output controls. Returning to a
visited language restores its overview controls; every language retains its own
saved settings and recordings. **Languages** provides detailed branch management.

Use **Add language** at Translate, or open **Languages**, after selecting a
transcription or corrected subtitle artifact. The project pins that exact source
checkpoint and edited timeline. Each language has its
own translation, voice setup, speech review, generation and exports. Adding
languages does not start translation or synthesis.

**Projects** groups the source and its language versions together. The overview
uses **Target language**; other language-specific pages use **Project language**
to switch their controls.
**Sources**, recording edits and **Languages** link to the shared source workspace.
Each version uses its pinned source; later source edits do not silently
rewrite translations or generated audio.

When a newer source is available, **Use newer source for added languages** updates
the checkpoint used by future languages. Existing versions retain their earlier
checkpoint, settings and assets, and display an earlier-source notice.

The Languages page shows the pinned source, timeline and independent readiness for
translation, review, voice, generation and export. Select languages to preview
an action, inspect its captured inputs and blocked reasons, then submit eligible
jobs. Completed children are preserved when retrying failures. Collect verified
exports as a manifest or a complete ZIP; subtitle-only exports do not need audio.

You can also choose **Translate into multiple languages** in the new-project wizard for
subtitles, voiceovers or recording edits. Select target languages with the
searchable checkboxes and choose subtitles only or subtitles with voiceovers.
The language plan is saved with the source project; correction is optional and
translation and audio generation take place in the language versions. The
overview shows the saved plan and next step. **Languages** lets you edit the
plan until the project is created. After reviewing the selected source, **Create
language workspaces** pins the chosen source and creates all selected languages
in one operation. Failed creation leaves no partial project or language sessions.

Through MCP, use `pandrator_create_translation_project` with the inspected
source session revision, transcription or correction artifact ID and an idempotency key. It
queues the creation and returns a work handle, because forking several languages takes a
minute or more: poll `pandrator_get_work`, then read the project with
`pandrator_get_translation_project`. Then
use `pandrator_create_translation_branches` with the project revision and
`targets: [{"target_language": "de"}, {"target_language": "ja"}]`. Inspect
the project from either the source or a branch with
`pandrator_get_translation_project`.

For the same deferred setup through MCP, pass `multilingual_setup` to
`pandrator_create_session`:
`{"target_languages": ["de", "ja"], "generate_voiceover": true,
"keep_source_subtitles": true}`. Inspect the saved setup and readiness with
`pandrator_get_translation_project`; update it through
`pandrator_update_session` before project creation. After source review,
use `pandrator_create_translation_project` with `create_planned_branches: true`
to create the project and planned languages in one queued job. Subtitle-only language
sessions preserve the original audio; voiceover sessions require independent
voice selection and speech-plan review. Each branch's language is applied to
translation, speech and export settings. Creating these workspaces does not
start provider work.

Translation runs in different language sessions can proceed concurrently.
Passive batches within each run retain sequential context and glossary
continuity. Claim and submit batches separately for each returned session.
If the pinned source checkpoint or timeline changes, adding another language
requires an explicit source-pin update rather than silently mixing source versions.

For a standalone alternative, use `pandrator_fork_session` with an exact
correction or translation checkpoint, the inspected session revision and an
idempotency key. Forks retain the edited base video, timeline and local review
evidence by default; generated voices and exports are independent. Set
`carry_media_assets: false` to omit the edited video and timeline. Evidence
dependencies are still preserved when the chosen subtitles cite them, so
those references remain valid. The original recording stays attached as a
shared library source.

## Importing an approved translation

On the **Languages** page every language has **Import subtitles…**. Choose a
`.srt` or `.vtt` file (UTF-8) and say whether it is the source text or the
translation into that language. Before anything is stored, the dialog says how
many captions the file has, which of them have no source text at their time and
which source captions have no translation, by number and time, and what the file
would replace. What it replaces stays under **Subtitles** as an earlier version.
A new source text is for that language only; the other languages keep theirs.

If you have a video and its subtitles from the start, give both to the dialog for
a new subtitle or voiceover project: the subtitles become the text and nothing is
transcribed. Subtitles that you add to a project with a recording later do the same,
and the recording stays in the project.

An assistant can import a translation as a `.srt` or `.vtt`
file from an approved folder, using `pandrator_import_subtitles` with
`stage: "translation"`. Every caption keeps its text, times and line breaks
(the files Pandrator writes are numbered from 1), and exports write it unchanged (overlap clamping, if you switch it on,
still shortens end times). The captions are linked to the project's current
correction, or else transcription; name another with
`translation_of_artifact_id`. The answer lists captions with no source caption
at their time and source captions without a translation. A file is refused if a
caption does not end after it starts, has no text, or if no caption is on screen
at the same time as any source caption. Editing the result later in Pandrator
makes an ordinary revision, which exports lay out again. A caption reworded in the
speech plan is laid out on its own; the others stay as approved.

## Changing settings in every language

`pandrator_patch_translation_project_settings` merges one settings section into
all language versions of a project, or the ones you name, with `exceptions` per
language (for example shorter lines for Japanese). If one language is refused,
none changes. Voice (`tts`) settings are saved in each language project.

## DeepL differences

DeepL starts from the same deterministic cue mapping and safely repacks text
for its request limits, but it is not prompted like an LLM. LLM model,
reasoning, context, timing, instruction, deletion, and batch controls therefore
do not apply to DeepL itself and are hidden when it is selected.

## Review before continuing

For correction, inspect deletions, cross-speaker merges, punctuation, names,
and split timing. For translation, inspect omissions, glossary consistency,
speaker labels, reading speed, and whether a natural target-language phrase can
fit the source window. Select the exact reviewed artifact before generating
speech or exporting.

For the no-extra-API workflow, read [passive dispatch](passive-dispatch.md).
For exact parameters and cue operations, read the
[subtitle pipeline reference](../reference/subtitle-pipeline.md).
