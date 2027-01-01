# Passive processing through MCP

Passive dispatch lets Pandrator coordinate language or editorial work without
calling a model provider itself. The model already running in Codex, OpenCode,
Claude Code, or another MCP host performs the work by claiming one bounded
packet, returning a typed result, and continuing until the run is complete.

Three passive workflows are available:

- subtitle correction and translation over stable cue IDs;
- PDF or EPUB source cleanup before audiobook narration preparation; and
- whole-document speech-text optimization before audio generation.

Use passive processing when the host model is capable but a separate model API
is unavailable, undesirable, or not worth configuring. It also keeps the
host's normal agent supervision and tool permissions around every batch.

## What “passive” means

Pandrator is the durable dispatcher, filesystem owner, and validator. It pins
the source and relevant output state, prepares deterministic evidence, leases
bounded packets, validates typed results, records an audit trail, and
materializes the final artifact only after every packet is accepted.

Pandrator does **not** choose or call a model in this mode. Provider keys,
provider model settings, token budgets, request timeouts, and model-iteration
limits are not part of a passive run. The MCP host decides which model works on
the claimed content.

Subtitle and speech-text runs default to serial processing and can also use
bounded parallel waves (`execution_mode=parallel`, `max_parallel_batches=2..8`).
Each wave shares the same context capsule; all its batches finish before the
next wave begins. PDF/EPUB source-cleaning phases remain sequential. The
separate [recording-edit workflow](../../pandrator_mcp/guides/workflows.md#media-editing)
uses one whole-recording batch followed by cut review.

The serial loop is:

```text
create run
   ↓
wait for deterministic preparation when required
   ↓
claim next packet ── none ready ──→ inspect run state
   ↓
inspect/search more of the pinned extraction when needed
   ↓
process the disclosed or explicitly inspected evidence
   ↓
submit typed result ── rejected ──→ repair under the same valid lease
   ↓ accepted
claim next packet
   ↓ final accepted packet
validated artifact materialization
```

Listing or inspecting a run returns metadata, not the source text. Claim is
the content-disclosure boundary and returns a short-lived `lease_token`. That
token belongs to one batch and cannot submit another.

## Subtitle correction and translation

A translation already approved as a file needs no run: import it as described
in [correction and translation](correction-and-translation.md#importing-an-approved-translation).

A subtitle claim identifies correction or translation and provides:

- one-based `batch_ordinal` for presentation;
- an explicit source-revision cue-ID namespace;
- `valid_cue_ids` and the only actionable `batch.cues` array;
- bounded previous-output and following-source context;
- timing according to `full`, `overlap_only`, or `none`; and
- the lease token and expiry.

Context is continuity evidence, not additional work. Use the declared
`cue_id`; never guess from an SRT number or array position.

A correction result contains `kind: correction` and operations over declared
cue IDs. A translation result contains `kind: translation`, exactly one item
per actionable cue ID, and optional glossary additions. Raw `response_text`
exists for adapters that can only return model text; MCP workers should prefer
the typed result.

Pandrator validates IDs, operation shape, deletion policy, speaker decisions,
translation coverage, and glossary changes. Correction can explicitly pin an
existing translation artifact; finalization then appends a revision to that
translation lineage instead of publishing it as source-language correction.

### Separate utterances without guessing speakers

For a mixed-utterance logical passage, call
`pandrator_inspect_dispatch_split_boundaries` with the claimed `batch_id`,
`lease_token`, and actionable `cue_id`. The response pages verified boundaries
with surrounding words and source timestamps. Submit a `split` with one more
replacement text than boundary IDs. Source gaps and word ownership are retained;
the server rejects foreign or stale anchors. If no safe boundary is available,
leave the passage intact and flag the uncertainty. Do not estimate a split time.

A split alone keeps its parts in one turn, so it can also shorten a long
passage. Where another person starts speaking, list that boundary in
`new_turn_boundary_ids` as well. Parts with different `speakers` are separate
turns too.

For a passage that itself starts with another person, submit an `edit`, `merge`
or `split` with `starts_new_turn: true`; the text may be unchanged. This
preserves a turn independently of speaker names.
Claimed `turn_id` values are durable boundaries, and correction or translation
must not merge across them. Word evidence is inspected on demand rather than
included in every claim.

After publication, use `pandrator_preview_subtitle_passages` and
`pandrator_patch_subtitle_passages` for a small wording or turn correction.
Pin the returned artifact hash, revision and composition hash; submit only the
changed logical passage IDs. This avoids replaying every batch for a name or
speaker handoff. `dry_run=true` executes the save validation without publishing,
and reports `previous_cue_count` and `retimed_cue_count`. Cues that share a
passage form a group, including chains where one cue shares a passage with the
next. A group you did not touch keeps its cues exactly. A wording fix keeps its
cue's timing, even in a cue that holds several short passages, when the cue is
a group of its own, its passages share one speaker, and the new text fits the
line and reading-speed limits (or is no longer than before). Any other change
recomposes the whole group it touches.
Preserve the accepted English artifact before starting another language, and
use persisted accepted output or its verified export as the authoritative text.

### Check ambiguous audio with another recognizer

Fragment evidence supports `whisper`, `parakeet`, `moss`, `qwen3`,
`azure_mai_transcribe_2_5`, `azure_mai_transcribe_2`, `azure_mai_transcribe_1_5`,
and `audio_llm`.
The claim's quality policy advertises the route catalogue, readiness, timing
method, and language support. A registered route need not be installed or
configured; choose a ready engine that supports the clip language. STT routes
reuse the application's configured engines and credentials. Audio-LLM evidence
is untimed. Evidence remains a comparison aid and never silently replaces the
correction text. One request can compare up to eight distinct routes.

Evidence summaries retain transcript text, context and provenance; request
`detail=full` only for raw segment and word timings. Compact claim manifests
retain route readiness and support for the source language while leaving full
language lists to the catalogue's `include_languages=true` view. Completion
receipts distinguish accepted batches from finalized artifacts. On a submission
timeout, inspect the run or replay the exact request and original idempotency
key; a new key is a new mutation.

STT settings accept `engine` as an alias for `stt_engine`; conflicting aliases
and unknown submitted STT keys fail validation rather than being silently
ignored.

## Passive PDF and EPUB cleanup

The document must already be a managed PDF or EPUB source attached to the
audiobook session. An agent can create a session, inspect reusable sources,
attach one with `pandrator_attach_existing_source`, or import a file returned by
`pandrator_browse_local_sources` with `pandrator_import_local_source`, and then
create a cleanup run. The operator must configure the named source root first;
the model receives only its name and relative entries, never arbitrary
host-filesystem access or an absolute path.

Creating a source-cleaning run queues deterministic preparation. PDF
preparation may include local, page-by-page OCR according to the requested OCR
settings. EPUB preparation uses the deterministic cleaned-text baseline and
retains structural metadata and navigation evidence. Neither path calls an
LLM provider. A book without any text, such as a scan with OCR switched off,
fails here, and the run's error message says what to do.

Poll `pandrator_get_dispatch_run` (`kind="source_cleaning"`) until the run is `ready`,
then process these phases sequentially:

1. `navigation`;
2. `boilerplate`;
3. `repeated_elements`;
4. `chapter_marking`; and
5. `text_repair`.

Each claim contains a phase description, capabilities, document summary,
bounded evidence, candidate blocks with stable IDs, server-owned proposals,
and the exact operation types permitted for that phase. A result must decide
every proposal exactly once with `accept` or `reject`. It may also add typed
operations over evidence actually disclosed in that packet.

Heuristic candidates are navigation aids, not a permission boundary. While a
phase lease is active, `pandrator_inspect_source_cleaning_dispatch_extraction`
can browse line ranges, search plain text or regular expressions, inspect
individual blocks and context, inspect document/navigation structure, preview
selectors, review heading/footnote candidates, and request EPUB markup when
the persisted index supports it. Independent inspections can be batched. Use
`view=working` for the document after accepted earlier deletions or
`view=baseline` to compare against the original deterministic extraction. EPUB
runs additionally expose `view=source`: a read-only structured index of the
publisher markup, navigation, links, IDs, classes, and other evidence retained
before deterministic cleanup. This lets the host investigate a suspected
omission without granting raw content authority over the result.

Every returned live block ID is recorded and promoted into that leased batch's
valid evidence scope. Baseline-only blocks that an earlier accepted phase
deleted remain inspectable for diagnosis but cannot be mutated. This preserves
an audit trail without forcing the host model to trust the detector's initial
candidate set. IDs returned only by `view=source` are listed as
`source_only_block_ids`; they are never promoted and cannot be used in an
operation. To restore or repair content found only in the source view, inspect
the surrounding baseline/working extraction and use an allowed operation over
its live block IDs. If no corresponding live block exists, treat that as an
extraction defect requiring explicit review rather than silently copying raw
markup into the cleaned book.

`find_footnote_candidates` is conservative by default: it returns candidates
supported by explicit note semantics, resolved references, backlinks, note
identity, or note-file structure. A bare numeric prefix is not enough because
captions and numbered prose otherwise dominate the result. Set
`include_ambiguous=true` only when you intentionally want those additional
low-confidence numbered lines for investigation.

PDF chapter proposals deliberately exclude weak section, note-number, and
decorative-title guesses. Those headings remain in the evidence and can still
be inspected and marked explicitly. This keeps automation conservative without
hiding the material needed for a model to disagree with it.

Packets are materialized sequentially. Before exposing a later phase,
Pandrator deterministically applies all accepted earlier operations to the
persisted index. Boilerplate, repeated-element, and chapter evidence therefore
describe the current working document rather than a stale copy of the original.

| Phase | Agent-authored operation |
| --- | --- |
| Navigation | `delete_blocks` |
| Boilerplate | `delete_blocks` |
| Repeated elements | `delete_blocks` |
| Chapter marking | `mark_chapter` or `unmark_chapter` |
| Text repair | `replace_block` for confirmed extraction defects, or `delete_blocks` for newly discovered extraction debris |

The agent cannot submit a rewritten book or an uninspected block ID. A
`replace_block` may contain up to 50,000 characters so a badly reconstructed
paragraph can be repaired without an artificial model-token budget, but it is
available only in the final text-repair phase and remains an explicit audited
operation. Broader structured selectors may appear in server-owned proposals;
the agent can inspect arbitrary selectors for evidence but cannot silently turn
an unreviewed selector into a bulk mutation.

The `evidence_limit` setting is a per-phase transport bound, defaulting to 500
items with an accepted range of 20–2,000. It is **not** a token budget or turn
budget. Use a larger value for books whose structural review genuinely needs
more candidates, while remembering that very large tool results also consume
the MCP host model's context. MCP application responses allow 8 MiB by default
and retain a 16 MiB safety ceiling.

After the last accepted phase, Pandrator reloads the persisted structured
index, applies all accepted operations deterministically, validates the
result, writes the rules/report/diff audit set, and registers a selected
`clean_text` artifact. The agent can then plan and execute narration
preparation through the normal workflow tools.

## Passive speech-text optimization

Speech optimization is available after an audiobook has `prepared_text` or
`clean_text`, or after a voiceover has transcription, correction, or
translation subtitles. PDF/EPUB files must be extracted first, and media must
be transcribed first. The dispatcher consumes only managed SRT, JSON, or TXT
speech text.

Create `pandrator_create_speech_optimization_dispatch_run`. Unlike document
cleanup, creation is immediately ready because there is no OCR or source-index
job. Claim batches sequentially with
`pandrator_claim_dispatch_batch` (`kind="speech_optimization"`).

The claim provides:

- written and target voice languages plus an optional TTS-service hint;
- the built-in meaning-preservation and speech-quality instructions;
- `valid_unit_ids` and the only actionable `batch.units` array;
- optional speaker data and one timing object per actionable SRT unit;
- accepted output from the preceding batch and following source text as
  read-only, timing-free context; and
- the short-lived lease capability.

Return `kind: speech_optimization` and exactly one non-empty `text` item for
every supplied `unit_id`, in the supplied order. Keep a unit unchanged when no
improvement is warranted. Do not translate, summarize, merge, split, omit,
reorder, or invent content. Context entries must not appear in the result.

A plain-text source is cut into units at blank lines; a paragraph longer than
the character target is cut at sentence ends, failing that at a space. The
separators are kept, so unchanged units give back the same file.

The defaults are generous: 20,000 target source characters and 100 units per
claim, configurable up to 1,000,000 characters and 500 units. A single source
unit is never split and may exceed the target. These are transport bounds, not
token or reasoning limits. The MCP host may use one model call for the full
claim, subdivide it, or assign its own subagents; Pandrator cares only about
the validated one-for-one result.

After the final accepted batch, Pandrator materializes a normal
`tts_optimized` artifact. SRT timing and revision speakers are retained; JSON
rows retain `source_text` and receive `tts_optimized_sentence`; TXT remains
plain text. The result records no Pandrator provider or model. Review it, then
generate representative takes and listen before a full run.

This passive stage is not an interruptible worker for an already-running TTS
generation job. Finish it before generation. The native UI can instead run
standalone optimization with a configured provider or optimize final speech
units during generation. The
[speech-optimization reference](../reference/speech-optimization.md) compares
those paths and their batching settings.

## Lease, retry, and conflict behavior

- Renew a lease before expiry when work is taking longer.
- Release it when stopping so the run does not wait for expiry.
- Retry the same logical mutation with the same idempotency key.
- A stale or mismatched token cannot submit.
- Serial runs allow one active lease. Parallel subtitle/speech runs permit
  the configured bounded wave; source-cleaning phases remain sequential.
- When the source, its revision, a selected stage or the output changes, the next
  claim or submission says so (`source_changed`, `finalization_conflict`) and the
  run ends: create a new one for the present text. A new name for the source
  changes nothing.
- `finalizing` means all batches were accepted but the result was not written,
  for example because the disk was full. Claim once more: that call writes it and
  answers with the receipt. Repeating the final submission with its key does the
  same.
- A correction or translation batch is laid out as subtitles when you submit it.
  Text that does not fit its time, or would change, is refused with the cue IDs
  in `details.cue_ids`. This neither ends nor renews the lease.
- If the finished text is refused after the last batch, only the batch
  concerned opens again: the run goes back to `running` and `error_message`
  names the cues. Claim it and submit it with that text changed.

A validation rejection is not permission to skip a packet or mutate the
source. Repair the typed result while its lease remains valid and resubmit it.

## Security and privacy boundary

Claimed text is disclosed to the model running in the MCP host. Whether that
model runs locally or at an external provider is a property of the host, not
Pandrator. Review the host's model and data policy.

Use least-privilege MCP scopes, bind one sidecar process to one fixed target,
and keep credentials outside model-visible configuration and tool arguments.
Passive dispatch needs application read and run authority. Importing a new
approved local file also needs application write authority; browsing configured
root names does not. Neither path needs Manager mutation or Pandrator credential
authority.

## Getting started through MCP

Install and configure the sidecar, enroll one target, run `doctor`, and add the
generated secret-free stdio fragment to the host you actually use. If an agent
should start from Downloads, a mounted library, or another host directory, the
operator must first expose that directory by an opaque root name. Then ask the
agent to inspect or create the session, browse and import the relative source,
create the appropriate passive run, process its batches in the selected mode,
renew or release deliberately, and inspect the finalized artifact before
continuing downstream.

Exact target, scope, host-configuration, and tool behavior belongs to the
[Pandrator MCP guide](../../pandrator_mcp/README.md). The
[subtitle pipeline reference](../reference/subtitle-pipeline.md) documents cue
and timing parameters; the
[document-ingestion reference](../reference/document-ingestion.md) documents
PDF/EPUB extraction and narration preparation. The
[speech-optimization reference](../reference/speech-optimization.md) documents
native and passive speech preparation.

### Bounded review and controls

Use `pandrator_get_dispatch_preview` after an accepted batch to inspect its
materialized output before processing the rest when editorial style is uncertain.
It does not publish or pause the run. It returns paged output rows, plus source
cues where native passage IDs support pairing. Legacy outputs without IDs remain
readable, with `source_pairing=unavailable` instead of a guessed comparison.

Use `pandrator_terminate_dispatch_run` to cancel an abandoned run or supersede it
with a compatible replacement. Supply the current status and an idempotency key.
Accepted batches remain available for inspection; revoked leases cannot submit.

Before translation or speech preparation, read `pandrator_get_workflow_inputs`
and select the exact reviewed artifact with `pandrator_select_workflow_input`.
Supply the manifest's outcome, producer-selection and translation-settings
revision fences. This commits the consumer input and producer selection together.
Correction descendants remain fresh on the selected source branch; translation
still requires its exact pinned source. A different artifact with identical text
is not automatically interchangeable.

### Compact MCP packets

Subtitle, speech-optimization and performance claims default to
`packet_format=compact` (`compact-v1`). Request `packet_format=standard` for the
full object representation. Orchestrated plans also default to compact: passive
phases retain `create_tool`, `create_arguments` and `loop`, while native phases
retain `tool` and `arguments`, without repeating those arguments under aliases.

For subtitles, map each `cue_rows` array through `cue_columns`, and resolve
`turn_index` through `turns`. IDs, text,
timing, evidence and dynamic context remain intact. Cache `manifest` by its
SHA-256 `manifest_hash`; on later claims supply `known_manifest_hash` only if
that exact manifest is retained by the model processing the batch. A mismatch
returns the full manifest. Policy
instructions refer to `batch.cue_count`, so different batch sizes do not change
the shared manifest. Never replace omitted context or source text with guesses.

Speech manifests contain the stable task fields and character dictionary;
`task` retains kind and output role. Performance manifests contain the batch's
instructions, schemas and policies; `batch.items` retains the actionable units
and their context. Changed policies or dictionaries invalidate the manifest.
The standard representation remains available for recovery or older consumers.

Hosts that consume `structuredContent` can request `response_mode=structured`
on all five passive claim tools, orchestrated plans, performance create/get,
and the other reads advertising that control. Full data appears once and text
is a short receipt. Text-only hosts should keep `response_mode=standard`.

Performance create/get return metadata by default; request `include_units=true`
to inspect a bounded page of units and saved annotations. After a performance
submission, claim the next batch. A complete claim points to plan inspection;
review the saved annotations before adoption. Other dispatch submission receipts
already contain status, counts, artifact IDs and recovery actions rather than
echoing the processed source.

Context is independent of presentation. At setup, choose `context_before` and
`context_after` for continuity; zero omits the corresponding boundary excerpts.
In an orchestrated plan, use `overrides.correction`/`overrides.translation` for
subtitle controls and `overrides.text` for speech `context_before`,
`context_after`, `include_timing` and `char_limit`. Keep contextual evidence
when pronouns, speaker turns, adjacent passages or a resumed run need it.

Correction can submit grouped `edits`, `deletes`, `merges` and `splits` instead of
`operations`; translation can use `items` instead of `translations`. Do not mix
both representations. Native coverage, speaker, utterance and split validators
still apply. Context capsules accept `overview`, `terminology`, `entities`,
`style_rules`, `decisions`, and `notes`; `context_delta` accepts those fields
except `overview`. Unsupported fields are rejected with validation details.

For readable subtitles and later voiceover, prefer `correction_style=publishable`:
remove incidental fillers, hesitations, false starts, stutters and accidental
repetition while retaining meaning and deliberate repetition. Utterance boundaries
are separate from speaker names. Preserve or mark them even when identity is
unknown; never infer a speaker change solely from a change in topic.

Discover fragment-transcription engines through
`pandrator_get_subtitle_evidence_routes`. The player uses the same catalogue.
Matching successful audio evidence is reused only with identical media, window,
language, engine/model and effective configuration. Editorial decisions are not
reused. `force_refresh=true` requests new evidence; provider calls retain their
existing disclosure and configuration requirements.
