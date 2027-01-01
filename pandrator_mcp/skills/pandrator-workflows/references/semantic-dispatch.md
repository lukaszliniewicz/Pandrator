# Correcting, translating, cleaning and annotating

How to create, claim, submit, renew and recover a run is in the guide `durable-work`. This page says
what good work in each kind of batch is, and how to share it.

## Before the first batch

Settle with the person: the language and its variety, form of address, terms that stay, what may be
removed, and for a translation who will read or hear it. Give it as `instructions`. Runs for
subtitles and for speech text also take a `context_capsule` with `terminology`, `entities`,
`style_rules`, `decisions` and `notes`; cleaning a book and the cuts of a recording do not.

For the same two kinds, choose the surroundings when you create the run. `context_before` and `context_after` give
neighbouring text to read. Keep the defaults if continuity matters. One model that still has its
last batch before it can set `context_before=0`. Leave the times out (`timing_context_mode="none"`,
for speech text `include_timing=false`) only if reading speed, pauses and overlap do not matter.
`char_limit` counts the source, not the whole packet: leave room for the rules and your answer.

## Sharing the work

Work alone when the text is short or each part leans on the one before. Otherwise a run with
`execution_mode="parallel"` lets 2 to 8 workers claim batches, if your client has sub-agents. Tell
each worker:

- the run ID, its `kind`, and to claim with an `idempotency_key` of its own; the same key returns
  the same batch;
- to read the rules in its own claim. That you have the manifest does not help the worker;
- the capsule, this page's section for the kind, and what the person decided;
- to submit its own batch, and to report only new names, terms and doubts in `context_delta`.

Finish all batches of a wave, compare what came back, settle differences in names and terms, then
start the next. Cleaning is never shared, and the cuts of a recording are one batch. Accepted text
is read back with `pandrator_get_dispatch_preview`; never hand in an older draft from memory.

## Correction

Return only changes: `edits`, `deletes`, `merges`, `splits`. An empty result keeps everything as it
is. Mend what was misheard, names, and punctuation. Take out fillers and false starts only if the
style of the run says so; keep meaningful repetition, hesitation, quotations and a speaker's way of
talking. Do not translate, smooth or complete.

Keep speakers that are marked, and add none that you only guess. If the sound has to decide, ask for
evidence (`subtitles`, "You cannot tell what was said"). Put what stays open into `uncertainties`. A
search on the web can settle how a name is written, not what was said.

## Translation

Return every caption once, in order, with its `cue_id`. Keep meaning, tone, terms, and what is left
open in the source. Say it as the language would say it, short enough to be read or spoken in the
time, without explanations. If a dub has little time, choose a shorter natural sentence, not a
phonetic spelling. For a translation you correct, look at the artifact and its language first: the
run is a `correction`.

## Cleaning a book

Decide on every proposal of the phase, `accept` or `reject`. Add operations only where the phase
allows them: `set_metadata`, `delete_blocks`, `mark_chapter`, `unmark_chapter`, `replace_block`. If
the evidence is thin, search the extraction; do not delete across the book on the strength of a
short excerpt, and do not guess what you have not seen. Keep footnotes and citations as the person
wants them. Cleaning neither shortens nor translates.

## Text for speaking

Return every unit once, in order, with `text` or `speech_xml`. Change how it is said, not what:
spell out numbers and abbreviations, respell names the voice would get wrong, in the language of the
voice. Keep existing marks, speakers and paragraphs.

**Only marking the speakers** (`annotation_only=true`): the words stay exactly as they are. For
units without marks return `unit_id`, `source_sha256` and `annotations`, as `multivoice-audiobooks`
describes. Compute the positions; do not count by eye. Do not invent a name for an unknown speaker.

## Directions

Direct sparsely. Give the narrator one steady manner and single lines only what the scene asks for;
a feeling on every sentence tires the listener. The words and blocks stay as they are.

## Before you submit

Every expected ID once and none from the context; the order kept; names and terms as in the capsule;
the seam to the batches before and after; no pronunciation spelling in written text. Pandrator
checks the form. Whether it is right is for you to check.
