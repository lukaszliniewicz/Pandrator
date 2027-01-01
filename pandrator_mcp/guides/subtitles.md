# Subtitle workflow

A subtitle session operates on an audio or video source:

1. **Transcribe** creates timed source-language cues.
2. **Correct** creates a distinct revision for punctuation, wording, cue merges,
   and splits without translating.
3. **Translate** creates a target-language revision and retains lineage to the
   source or corrected cues.
4. **Preview** compares source, correction, and translation selections.
5. **Export** writes selected cues as SRT or VTT, or concatenates a transcript.

Correction and translation are separate review decisions. Inspect the workflow
snapshot and selected artifact IDs before continuing downstream. Selecting an
older upstream revision can invalidate or clear dependent selections; use the
reported impact rather than assuming downstream work is still current.

For a small change to accepted text, use `pandrator_preview_subtitle_passages`
with the exact artifact ID. It returns logical passage IDs, speaker turns,
source hash, document revision, and composition hash. Pass those guards to
`pandrator_patch_subtitle_passages` with only the changed passages. A
`starts_new_turn: true` edit can keep the text unchanged and does not require
inventing a speaker name. The server preserves other passages, source word
anchors, and evidence. Logical passage IDs, displayed SRT ordinals, and dispatch
cue IDs are separate namespaces.

Use `dry_run: true` to validate a passage patch or text replacement through the
same backend checks as a save. It creates no artifact or idempotency receipt;
the same key can then commit the reviewed request. A display cue containing
multiple logical passages must be edited through the passage tool. Existing
cue patches and text replacements retain exact display and passage references.

Speech recognition may run locally or through a provider depending on the
configured engine. Translation may use an LLM or a translation provider. An
exact plan should disclose remote data transfer and identify the selected input
revision.

Hotwords (`stt_hotwords`) are passed to every local engine, but they do not
reliably fix names. With Parakeet they made no visible difference in testing,
so check names, places and terms during correction. New transcriptions trim a
cue's end when it would overlap the next cue, and split numbers that Parakeet
glues to the word before them ("for16"). For subtitles made earlier, the
subtitle setting `clamp_overlaps` trims overlaps at export without changing the
text.

## External-model dispatch

For a correction or translation that an external model will process, create a
dispatch run and pull its batches sequentially. Run metadata is safe to list or
inspect, but the canonical task packet is disclosed only by claiming a batch.
Correction may explicitly target either a transcription or an existing
translation artifact. In the latter case `kind` remains `correction`, while
`output_role` is `translation`: the result appends a same-language translation
revision instead of being mislabeled as a source-language correction.
Compact claims default to actionable `batch.cue_rows`, decoded with
`cue_columns` and `turns`; explicit `packet_format=standard` uses `batch.cues`.
`batch.context` contains
bounded continuity evidence that must not be submitted. Use only the stable
`cue_id` values declared by `id_namespace: source_revision_cue`. Keep the
short-lived `lease_token` paired with that batch.

Submit typed correction operations or typed translation items. Timing appears
once with each actionable cue when requested; `none` mode has no timing values.
`response_text` is retained for legacy raw-model adapters, not as
the preferred MCP path. A validation rejection means repair and resubmit under
the same active lease; it does not authorize changing the source or skipping a
batch. Renew long work, release abandoned work, and inspect the automatically
finalized artifact after the last accepted batch. Handle source/output
conflicts, stale leases, busy runs, and `finalizing` as explicit states: a
conflict ends the run at the next claim or submission, and a claim on a
`finalizing` run writes its result.

Use `pandrator_get_workflow_inputs` and `pandrator_select_workflow_input` to pin
an exact corrected revision for translation or speech. The selection is atomic
and revision fenced. Read an accepted sample with `pandrator_get_dispatch_preview`
when style needs checking; cancel or supersede an abandoned run through
`pandrator_terminate_dispatch_run` before restarting.

For readable source subtitles, `correction_style=publishable` removes incidental
disfluencies. Keep meaningful repetition and utterance boundaries independently
of speaker names. Translation preserves the cleaned source's meaning and turns.
A passage you leave without an operation is kept verbatim, fillers included.
After the run finalises, `pandrator_get_dispatch_run` reports `filler_check`;
when its `status` is `fillers_remaining`, fix the listed passages with
`pandrator_patch_subtitle_passages` before translating. The check covers
English fillers only.

Compact claims (the default `packet_format=compact`) encode cues as `cue_columns`/`cue_rows`
and turns as a lookup table, and leave out a column that is empty in the whole batch. In a
parallel run every worker claims with an `idempotency_key` of its own. Retain the first `manifest` by `manifest_hash` before
supplying `known_manifest_hash` on subsequent claims. Grouped correction edits
and translation `items` reduce repeated fields without changing validation.
Use `response_mode=structured` only when the host consumes `structuredContent`;
otherwise retain the default full text response. Fragment evidence engines come
from `pandrator_get_subtitle_evidence_routes`, with `force_refresh` available to
bypass matching successful evidence. See the repository passive-dispatch guide
for the complete protocol.

Evidence reads default to `detail=summary`: candidate text, padded context,
model/timing provenance, counts and transcript artifact references remain
available. Use `detail=full` when the individual word or segment timings are
needed. Compact claim manifests omit complete supported-language lists; request
`pandrator_get_subtitle_evidence_routes` with `include_languages=true` to inspect
those lists.

Final-batch submission allows at least 120 seconds for synchronous artifact
finalization. If the response still times out, retain the exact submitted
result, lease token and idempotency key. Inspect the run or retry the same
request with the same key; do not start another translation from an older
cached draft. `pandrator_get_dispatch_preview` reads persisted accepted output.

Workflow status and artifact inventories request summary API responses before
HTTP encoding. Artifact role/kind filters apply before the limit. Published
dispatch and reviewed subtitle artifacts include reading-speed/layout counts,
up to 20 issue locations, and a normalized text-integrity comparison. These
diagnostics report unresolved delivery constraints; they do not shorten the
translation or prove alignment against the recording.

File exports retain explicit cue windows and report duration/CPS conflicts
instead of extending a final cue to satisfy a nominal reading target. Ordinary
body prefixes such as `Tonight:` are preserved. An independent body/structure
check prevents publishing text lost during subtitle formatting.
Review the selected current or historical display source; caption formatting
does not synthesize speech or change selected recordings.
