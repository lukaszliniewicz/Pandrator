# Subtitle-to-speech pipeline and parameter reference

This is the durable map of Pandrator's subtitle, correction, translation, and
voiceover data flow. It describes both native UI/API execution and passive MCP
dispatch. Defaults below are the web-workspace defaults.

For task-oriented instructions, start with
[your first subtitles](../getting-started/first-subtitles.md),
[your first voiceover](../getting-started/first-voiceover.md), or
[passive dispatch](../guides/passive-dispatch.md). This page owns the technical
stage and parameter model; the workflow guides deliberately do not repeat it.

## The pipeline in one pass

```text
audio/video
  -> STT engine output
  -> engine-neutral timed segments and words
  -> deterministic display cues (transcription revision)
  -> optional correction revision
  -> optional translation revision
  -> optional reviewed display/speech variants
  -> speaker-safe speech blocks
  -> immutable generation plan, generated takes, and selections
  -> timing alignment and audio assembly
  -> subtitle/audio/video export
```

The important distinction is that display cues, LLM batches, and speech blocks
are different objects:

- A **timed word** is the finest STT-aligned token.
- A **display cue** is a readable, timed subtitle event. It is what SRT/VTT and
  the subtitle review UI show.
- An **LLM batch** is a temporary semantic work unit containing several display
  cues. Its boundary is not a subtitle edit.
- A **speech block** is a synthesis unit. It may cover several display cues, or
  one long cue may produce several speech blocks.
- An **alignment group** joins speech blocks that share a source timing window
  so their audio is fitted together rather than made to compete for that window.

Documents and revisions preserve stage history. Artifacts identify files;
document revisions and segment lineage identify editable subtitle state. A
downstream result is pinned to the exact upstream artifact, revision, content
hash, and relevant stage selections.

## 1. STT output and normalization

Pandrator first makes a processing copy of the source media, then runs the
selected STT engine. Engine-specific JSON is adapted to
`pandrator.transcript.v1`:

- `TimedSegment`: text, `start_ms`, `end_ms`, optional speaker, identifier,
  metadata, and zero or more words.
- `TimedWord`: text, `start_ms`, `end_ms`, optional speaker, confidence, and
  engine metadata.
- `NormalizedTranscript`: ordered segments, source format, language, and
  metadata. Downstream code consumes this rather than an engine's private wire
  format.

| Setting | Default | Effect |
| --- | --- | --- |
| `stt_engine` | `auto` | Selects the speech-to-text engine: local CrispASR Whisper, Parakeet, MOSS or Qwen3 ASR, or a configured Azure Speech MAI-Transcribe profile. |
| `stt_model_quantization` | `f16` | Model precision/quantization. Lower precision saves memory and may reduce accuracy. |
| `stt_compute_backend` | `auto` | Chooses CPU, CUDA, Vulkan, Metal, or automatic selection. |
| `stt_compute_device` | `0` | Device index when the backend exposes more than one device. |
| `stt_language` | `auto` | Fixed recognition language or automatic detection. |
| `stt_threads` | `0` | Worker-thread override; zero lets the runtime decide. |
| `stt_chunk_seconds` | `0` | Longest piece a local engine hears at once; zero uses the engine policy. Whisper hears at most 28 seconds, Parakeet at most 120. |
| `stt_chunk_overlap_seconds` | `3.0` | Re-decoded overlap for non-MOSS chunk stitching. More overlap protects seams but costs time and can duplicate text. Not used for pieces that are cut at pauses. |
| `stt_hotwords` | empty | **Names and terms**: words to spell right. MOSS ignores them. |
| `stt_lid_backend` | `whisper` | Language-identification backend. |
| `stt_beam_size` | `1` | Search breadth. Larger beams cost more and are not automatically better for every engine. |
| `whisper_prompt` | empty | Whisper-specific vocabulary/context hint. |
| `parakeet_decoder` | `tdt` | Parakeet decoder selection. |
| `diarization_enabled` | `false` | **Tell speakers apart**: numbers the speakers for Whisper, Parakeet and Qwen3 ASR, with a 107 MB model that is downloaded once and knows up to eight people. With Local speech models (audio.cpp) installed, every word gets its speaker and a subtitle line is divided where the speaker changes; without them each passage gets one speaker. MOSS always tells speakers apart; for a recording longer than two minutes it uses the same model, since it would begin to count afresh in each part. |
| `diarization_method` | `sortformer` | `foxnose` (**More than eight people**) is for larger groups. It misses more changes of speaker. |
| `moss_max_chunk_seconds` | `120` | MOSS context window when the general chunk size is automatic. |
| `moss_chunk_overlap_seconds` | `0` | MOSS overlap is separate and off by default because native speaker turns make duplicated overlap especially harmful. |
| `moss_vad_enabled` | `false` | Enables VAD before MOSS decoding. |
| `moss_ctc_alignment_enabled` | `true` | Adds word-level CTC alignment to MOSS segment output. Without timed words, cue composition falls back to timed segments. |
| `moss_ctc_aligner_model` | `auto` | Selects the MOSS word aligner. |
| `moss_ctc_padding_seconds` | `0.5` | Audio padding around a segment sent to the word aligner. |
| `crispasr_vad_enabled` | `true` | Finds the speech with Silero VAD and cuts the recording at its pauses. Whisper may repeat sentences in long recordings without it. |
| `crispasr_vad_threshold` | `0.5` | Speech-probability cutoff. Higher is stricter. |
| `crispasr_vad_min_speech_ms` | `250` | Rejects shorter detected speech islands. |
| `crispasr_vad_min_silence_ms` | `800` | Pause at which a recording is cut. With the default, Whisper and Parakeet are cut at pauses of 1.5 seconds; any other value is used as it is, from 300 up. |
| `crispasr_vad_speech_pad_ms` | `30` | Context added around detected speech. |
| `crispasr_vad_max_speech_seconds` | `300` | Longest piece between two cuts, at least 5 seconds for Whisper and Parakeet. A longer one is cut at its longest pause, or at its quietest spot where there is no pause. |

Normalization also repairs implausible word spans and removes strong,
time-aligned MOSS seam duplicates before cue composition.

Overlapping source segments keep their word sequence during cue composition;
timestamps do not interleave their text. Media-edit rendering independently
checks the composed subtitle text against the retained source cues before
publishing it. Original word timestamps remain available as timing evidence.

## 2. Initial display cues

When timed words exist, Pandrator builds one source string with word-to-character
spans, scores possible boundaries, and finds a low-cost global partition. It
will not cross a speaker change or a hard silence. Sentence punctuation,
clause punctuation, speaker changes, SaT boundary probability, gaps, weak cue
starts/ends, duration, and reading speed all influence the chosen boundaries.

| Setting | Default | Effect |
| --- | --- | --- |
| `language_defaults` | `true` | Use language profiles: Japanese 16 units/7 CPS, Chinese 16/9, Korean 16/12, other languages 60/20. |
| `max_chars_per_line` | `60` | Preferred visual line width when automatic language defaults are disabled. Final wrapping uses linguistic and balanced-line heuristics. |
| `max_lines` | `2` | Maximum display lines per cue. |
| `max_cps` | `20.0` | Reading-speed target in visible characters per second. It is a cost/extension target, not permission to shred a fast phrase into tiny cues. |
| `min_duration_ms` | `833` | Desired minimum display duration when the following cue leaves room. |
| `max_duration_ms` | `7000` | Maximum display duration and one limit on cue capacity. |
| `min_gap_ms` | `80` | Desired presentation gap between adjacent cues. Source word timing wins when there is no room. |
| `phrase_gap_ms` | `900` | A meaningful pause that rewards a boundary and permits compact same-speaker cues to be regrouped when the display constraints still fit. |
| `hard_gap_ms` | `1500` | Silence a display cue may never cross. This is deliberately lower than the LLM editorial pause default. |
| `sentence_boundary_threshold` | `0.25` | Minimum SaT boundary probability allowed to affect the optimizer. |

If word timing is unavailable, Pandrator finalizes the engine's timed segments
instead. Display cue numbers are regenerated in timeline order; immutable
revision lineage, not an SRT number alone, is the durable identity.

### Language settings in multilingual projects

New translation branches start with `language_defaults=true`, even when the
source or application defaults use custom limits. Each source and translated
subtitle track resolves its own language profile. Duration, gap, and maximum-line
settings remain inherited; line-length and reading-speed settings use the profile.

Set `carry_source_subtitle_settings=true` in the multilingual setup or an explicit
branch target to carry the source’s effective subtitle settings instead. The UI
exposes this as “Use source subtitle settings in new languages.” This choice affects
only new branches. Existing sessions and ordinary forks keep their settings.
Automatic sessions follow language changes; custom sessions retain their limits.
The settings editor displays the resolved profile and calls reading speed a target,
because dense speech and fixed timing can leave cues above that target.

## 3. Correction and translation

Native UI/API execution calls a configured LLM provider. Passive MCP dispatch
does not: Pandrator snapshots and queues work, while the model already running
in Codex/OpenCode/etc. claims and processes each batch itself. Both paths use
the same cue identity, batch construction, timing policy, and editorial
instructions.

Shared settings:

| Setting | Default | Effect |
| --- | --- | --- |
| `char_limit` | `6000` | Maximum source characters in a semantic batch. |
| `max_segments_per_batch` | `40` | Maximum actionable cues in a batch. The first reached limit wins; the splitter prefers a sentence or speaker boundary and will not cut an overlap when avoidable. |
| `llm_concurrent_calls` | `1` | Native execution concurrency. One is quality-first because previous accepted output and evolving glossary can flow forward. Passive dispatch defaults to one batch at a time and allows 2 to 8 parallel batches on request. |
| `context` | `true` | Enables boundary continuity context for native LLM work. |
| `context_before` | `8` | Maximum previous corrected/translated output cues supplied as non-actionable context. |
| `context_after` | `2` | Maximum following source cues supplied as non-actionable context. |
| `timing_context_mode` | `full` | `full`, `overlap_only`, or `none`; see below. |
| `substantial_gap_ms` | `2000` | In `full` mode, tells the model which audible pause normally deserves a rhetorical boundary. It does not change cue timing. |
| `no_remove_subtitles` | `false` | When true, correction cannot delete and translation cannot emit `[REMOVE]`. |
| `instructions` | empty | User policy appended to the stage's built-in protocol. |
| `model_name` | default model | Native LLM only. Passive dispatch uses no Pandrator model. |
| `reasoning_effort` | model default | Native LLM only; stronger reasoning can help difficult passages but costs latency/tokens. |
| `request_timeout_seconds` | `600` | Native provider request deadline. It is separate from a passive batch lease. |

Timing disclosure is exact:

- `full`: every actionable cue has one `timing` object with `start_ms` and
  `end_ms`, plus either its preceding gap or positive overlap when applicable.
- `overlap_only`: only a cue with positive overlap has a `timing` object, and
  that object contains only `overlap_with_previous_ms`.
- `none`: no timing key or timing value is model-visible. Legacy boolean false
  now maps to this mode; overlap no longer leaks through it.

Correction returns typed operations over stable source-revision `cue_id`
values:

- `edit`: one cue, one replacement; timing is retained.
- `delete`: one or more consecutive cues, no replacement; forbidden by
  `no_remove_subtitles`.
- `merge`: consecutive cues; the replacement spans their combined time.
- `split`: in a logical-passage passive run, one cue and multiple replacements
  separated by verified source-word anchors. Inspect candidate boundaries with
  `pandrator_inspect_dispatch_split_boundaries`, then submit their ordered IDs
  as `split_boundary_ids`. Missing, stale, overlapping, or text-mismatched word
  evidence cannot be replaced with estimated timing. Legacy display-cue
  correction retains its proportional split behavior.

An `edit`, `merge` or `split` can set `starts_new_turn: true` without assigning a
speaker. The parts of a logical split stay in one turn, except after a boundary
listed in `new_turn_boundary_ids` or where the given speaker changes. Durable `turn_id`
values preserve utterance separation through translation, subtitle projection,
speech preparation, and regrouping; matching or unknown speaker labels do not
authorize merging across these boundaries.

Cross-speaker merges require an explicit valid speaker decision. Line wrapping
is never an LLM responsibility; deterministic subtitle finalization runs after
editing.

New passive runs snapshot the effective subtitle settings at creation. At
publication, correction and translation results are wrapped and split to that
snapshot's display capacity. Word partitions are balanced rather than leaving
one-word tails. Timing reserves reading time, minimum duration and internal gaps
when the available interval permits it. Publication may locally reflow up to
three adjacent intervals of the same known speaker, spanning at most three
maximum cue durations, to repair inherited short fragments, excessive reading
speed or contradictory same-speaker overlaps. It does not cross a phrase-sized
pause, a speaker change or a change in review metadata. Added reading time uses
only empty trailing space, at most one phrase-gap duration, and stays inside the
source timeline. Genuine brief replies may remain below the minimum duration
when another speaker leaves no room. This is bounded editorial timing, not a new
acoustic alignment. Already-published artifacts remain immutable.

A subsequent deterministic boundary pass considers two or three neighboring
display cues when a boundary strands a short fragment or ends on a function
word. It retains existing breaks or introduces new ones at sentence/clause
punctuation, subject to layout, reading-speed and duration limits. Numeric
ordinals and date separators are not treated as new sentence breaks. If no
strictly better partition fits, the original cues stay. The backend can consult timed
words from the exact source ancestry; these words are not added to correction
or translation model packets. Same-language lexical matches provide timing
anchors, with interpolation for edited words. Translated text uses estimated
timing instead of matching target words against foreign-language audio. Real
long pauses, speaker changes, review boundaries and existing cross-speaker
overlaps remain protected. A generated SRT gap may be repaired only when source
speech provides evidence that it is artificial. This is a bounded presentation
repair, not forced acoustic alignment or another language-model pass.

Translation and unchanged correction cues retain the source review state, note,
evidence IDs and uncertain source cue IDs. Reflow preserves these fields on every
resulting display cue; it never merges uncertain and clear passages together.

Cue finalization sorts events by start time and limits added reading time to
available space. It does not shorten an existing speech interval merely because
another speaker overlaps it. Untimed source cues receive duration adjustment only
once, after their neighbours are known. Source overlap is preserved for editorial
review; it is not automatic permission to combine different speakers into one
semantic cue. A two-speaker display cue requires separate attribution for both
contributions and cannot be represented by assigning both texts to one speaker.

Changing settings does not rewrite existing subtitle artifacts. For a media edit,
render the reviewed edit revision with `subtitles_only: true` to recompose the cut
source captions from their word timestamps before creating a new passive correction
run. This option is available on the media-edit render REST endpoint and
`pandrator_render_media_edit` MCP tool. It publishes subtitles and timed words without
encoding or replacing video. Omit the option for the existing full render. Translation
still submits exactly one item per input cue; display finalization can create more
cues in the resulting artifact.

LLM translation returns exactly one translation for every actionable `cue_id`
and may return only new `glossary_updates`. Manual glossary entries remain
authoritative. DeepL translation starts from the same deterministic cue mapping,
then repacks semantic groups up to its safe request-size limit. LLM batch,
timing, context, glossary, removal, instruction, and model-reasoning controls do
not apply to DeepL itself and are hidden when that backend is selected.

Web research, when enabled, is a separate bounded grounding pass. Global mode
researches the stage once; per-chunk mode researches each processing chunk.
Its evidence is kept separate from editable subtitle text and glossary state.

### Passive dispatch contract

Creation pins `kind`, source artifact/revision/hash, languages, instructions,
batch/context/timing policy, deletion policy, and glossary. Claim returns:

- one-based `batch_ordinal`;
- a canonical `task` contract;
- `batch.id_namespace = source_revision_cue`;
- `batch.valid_cue_ids` and the only actionable `batch.cues` array;
- `batch.context.previous_output` and `following_source`, which are never
  actionable and contain no timing;
- one short-lived `lease_token` and expiry.

Correction submission is `{kind: "correction", operations: [...]}`. Translation
submission is `{kind: "translation", translations: [...], glossary_updates:
{...}}`. Raw `response_text` remains a compatibility adapter only. Invalid
content retains a still-valid lease for repair. Batches are accepted in order;
only the final accepted batch atomically materializes the new stage artifact.

Passive-only controls:

| Parameter | Default | Effect |
| --- | --- | --- |
| `kind` | required | Chooses correction operations or one-for-one translation items. Pandrator never chooses a model. |
| `source_artifact_id` | selected eligible stage | Pins an exact transcription/correction artifact instead of relying on a later “current” lookup. |
| `source_language` / `target_language` | session values | Describe the task; translation requires a target language. |
| `glossary` | empty | Initial manual translation mappings. These remain authoritative over model-proposed additions. |
| `idempotency_key` | required for MCP writes | Identifies one logical create/claim/renew/release/submit action. Retry the same payload with the same key; use a new key for the next action. |
| `lease_seconds` | `900` | Gives a worker 30–3,600 seconds. Renew with the matching `batch_id` and `lease_token` before it expires. |
| `lease_token` | returned by claim | Short-lived capability scoped to one batch. A stale or mismatched token cannot submit. |
| `result` | preferred | Typed correction or translation result validated against the run and current cue IDs. |
| `response_text` | compatibility only | Legacy raw JSON/model text; mutually exclusive with `result`. |

Claim reports `run_status` and `batch_status` separately. This prevents an
idempotent replay of an already accepted batch from being mistaken for a
finished run; the next action remains “claim the next batch” until final
materialization completes.

## 4. From display cues to speech blocks

Speech blocks optimize synthesis, not subtitle display. By default
(`speech_block_generation_mode = "passage"`, shown as **Separate passages**)
each timed passage is generated as its own block: nothing is packed, and
`speech_block_merge_threshold` has no effect. The character cap is a maximum,
not a target; long passages still split at natural boundaries. The older
combined-block grouping is available as `legacy` (**Legacy grouping**) and then
packs nearby complete utterances when safe. Unfinished same-speaker utterances
are reconstructed before splitting in both modes.

| Setting | Default | Effect |
| --- | --- | --- |
| `speech_block_generation_mode` | `passage` | `passage` keeps each timed passage independent; `legacy` enables the historical packing of complete utterances. |
| `speech_block_min_chars` | `10` | Soft quality target used to avoid tiny fragments where possible. It is not a hard rejection rule. |
| `speech_block_max_chars` | `220` | Hard maximum text sent to TTS. Long utterances are split using punctuation, conjunctions, whitespace, then a hard fallback. |
| `speech_block_merge_threshold` | `1500` | Maximum ordinary gap for packing nearby complete utterances in `legacy` mode only. Speech blocks remain reviewable before synthesis. |
| `speech_block_continuation_threshold_ms` | `3000` | Maximum gap for reconstructing an unfinished same-speaker sentence before size splitting. |
| `speech_block_max_internal_gap_ms` | `4000` | Independent hard guard: no speech block may span a larger internal silence, even if the sentence is unfinished. |
| `speech_block_regroup_enabled` | `false` | Optional second pass in passage mode. It regenerates timing-compatible adjacent same-voice passages as one group with the same provider and model. First-pass takes stay as the fallback. |
| `speech_block_regroup_max_mismatch_ms` | `500` | Maximum take-to-span difference for regroup candidates and regenerated groups. |
| `speech_block_regroup_max_mismatch_percent` | `15` | Maximum take-to-span difference as a percentage of the source span. Both limits must pass. |
| `speech_block_regroup_max_gap_ms` | `300` | Maximum source gap between adjacent passages in one regroup group. |
| `speech_block_regroup_max_passages` | `3` | Maximum passages in one regroup group, never more than 8. |
| `speech_block_regroup_max_boundary_shift_ms` | `500` | Maximum estimated displacement of every internal boundary in a regroup group. |
| target language | session target | Selects language-aware sentence/conjunction splitting. |

Reviewed display text and reviewed speech text are partitioned as a pair. The
spoken variant stays under the TTS limit; the display variant is not duplicated
merely to satisfy that limit. Each block keeps exact contributing subtitle
references, speaker, and `alignment_group`.

These three gaps answer different questions and should not be conflated:

- subtitle `hard_gap_ms` (1500): may a display cue cross this silence? No.
- LLM `substantial_gap_ms` (2000): should prose normally preserve a rhetorical
  boundary here? Yes, as editorial evidence only.
- speech-block continuation/internal-gap settings (3000/4000): may unfinished
  speech be reconstructed, and what silence may synthesized audio span?

## 5. Generation, alignment, and output

The speech-block list becomes an immutable generation plan. Each segment has a
revision, voice/service/model settings, generated takes, and a selected take.
A segment no edit changed is shared by every plan revision that lists it, with
its takes and selection, so an older revision shows its current selected take.
Changing a take does not rewrite the subtitle revision. `tts_batch_size` (10)
is a request/streaming throughput preference negotiated with the service;
`max_attempts` (10) bounds generation retries. Service-specific sampling and
voice parameters affect sound, not subtitle or speech-block boundaries.

The optional TTS setting `speech_block_early_repair_enabled` defaults to `false`.
It controls the automatic second pass of a full voiceover run. After a complete
generation run, it checks blocks containing multiple
whole cues for a shortfall of at least 1000 ms and 20%, including start delay
and any delay carried from earlier speech. A reliable sentence or
clause boundary must also offer an estimated improvement of at least 1000 ms
at a later cue's start. This estimate uses the spoken-text proportions; it does
not claim word-level alignment. Invalid or stale cue spans are skipped.
A finished run does not need this flag; see the explicit request below.

The thresholds are available in **Block settings → Repair thresholds**, and in
the session's `tts` settings through MCP:

| Setting | Default | Allowed range |
| --- | --- | --- |
| `speech_block_early_repair_min_shortfall_ms` | 1000 | 100–60000 ms |
| `speech_block_early_repair_min_shortfall_percent` | 20 | 1–95% |
| `speech_block_early_repair_min_advance_ms` | 1000 | 100–60000 ms |
| `speech_block_early_repair_min_child_span_ms` | 1000 | 250–60000 ms |

Generation uses its saved settings snapshot. Incoming-delay protection,
reliable cue mappings, and meaningful text boundaries remain mandatory.
An explicit request instead uses the thresholds resolved at request time.

At most one boundary is tried per original block: the one that brings the
subtitles closest to their words. The pass estimates where each half would
land from the length of the existing take, spread evenly over its text, and
leaves out a place where the second half would run into the next block or where
the subtitle that trails most would still trail about as much. A sentence end is
preferred to a clause mark, and that to a comma, unless the lesser mark is more
than a second better per step. A block that itself starts late is judged by what
it can still gain. Early-finish repair works
in legacy or passage-first mode; if both repair and regroup are selected,
repair wins and only one post-generation pass runs. Passage regroup is also
unavailable while semantic text context is enabled. With semantic text context
enabled, both new children receive freshly frozen context from their staged
revision; unchanged neighbouring takes with different before/after context
are regenerated as well. Before those neighbours are synthesised, a candidate
is skipped with `neighbour_growth_precheck` when the split's modelled advance
does not even cover the pause between the new halves: the second half would
start no earlier, so the pass would reject the attempt as added delay. Window
slack is not used for skipping. A longer refreshed neighbour is measured with a
forward placement instead of being rejected on its raw duration: growth is
accepted while it does not push later speech, and a rejected attempt reports
`context_neighbour_added_delay`. A repair is also rejected when the split
introduces later drift.
Performance/casting
plans still require manual review before changing their block IDs.
New children are generated in an inactive plan version; unaffected takes are
reused. The version becomes active only if synthesis and timing validation
succeed and source choices remain unchanged. Original takes and plan versions
remain available. Cancellation or failure retains the last accepted version.
Individual selected-take regeneration does not trigger this pass, and neither
does voicing passages changed after a finished voiceover. A run started with
`missing_only` that voices what an interrupted run of the whole plan left (one
that was paused, canceled, failed or stayed partial) does get it, also when
passages were edited in between: the run records the interrupted one as
`completes_generation_run_id`. A run whose settings ask for the pass and that
goes without it says why in `second_pass_skip_reason`: `partial_selection`,
`pinned_plan` (a translation refresh), `speaker_plan` (casting or performance
directions) or `context` (regrouping only).

A completed voiceover can request the same non-destructive pass without
synthesising its original blocks again:
`POST /api/v1/generation-runs/{run_id}/repair-timing` with an optional
`{"preview": bool}` body and an optional `Idempotency-Key`.
The endpoint requires run permission and accepts a completed source run on the
active speech plan, whatever its frozen settings said about the automatic pass.
Audio-version and second-pass child runs are excluded. Repair thresholds come
from the session's settings as they resolve at request time, clamped to the
documented ranges, and are frozen into the job payload; synthesis still uses
the run's frozen TTS settings, so a new take's audio identity matches the run.
With `preview=true` the request queues a CPU-only `generation.repair-preview`
job (no TTS resource) and returns 202 with its job receipt; an already running
preview for the same run is reused with 200. The job's result lists the
candidate blocks (ordinal, segment ID, shortfall and the proposed split), their
count and the estimated synthesis calls, which are two takes per candidate plus
at most one for each neighbouring block whose context a split can change.
Candidates the neighbour growth pre-check would skip report that reason and
count no calls. Measuring every block takes about a minute on a 480-block dub,
which is why it is not a synchronous response. The job stages no revision and
writes no audio.
It queues one durable `generation.repair-existing` job per run. Retries reuse an
active job, or a completed job that finished checking at least one block; a
failed, canceled or stopped pass, a zero-checked skipped pass, or a partial pass
that stopped or failed inspection can be retried with a fresh job while the root
stays on the active plan. A request is refused while a previous pass is still
stopping, and a staged second-pass child cannot be repaired again. A completed
job that checked blocks is not run twice through this endpoint, including one
where every attempt was rejected or no split was needed. An automatic pass inside
a generation run writes no repair-job receipt, so it cannot be reused here: a
later explicit request is admitted only while the original root is still the
active plan, which in practice means the automatic pass applied no change. Once
any second pass activates a staged revision, the root is stale and the request is
refused. The job records checked/candidate/attempted/applied/rejected counts,
with no new root audio takes. A missing, incompatible or stale original
semantic-context snapshot causes a fail-closed skipped result, not a mass
re-synthesis. The original takes remain available throughout.

The answer of a generation operation names the run to use once it has ended:
`result_generation_run_id` is the run with the accepted repairs, or the
generated run itself. `coverage` describes `generation_run_id`, and
`result_coverage` the repaired run when there is one. Its `timing_repair`
says what the pass did or why it was skipped. An export plan that names a run
repaired afterwards warns and gives the repaired one as
`chosen_run.repaired_generation_run_id`.

Speech-plan history identifies these revisions as automatic and exposes
`repair_status` (`pending`, `applied`, `not_applied`, `failed`, `stopped`, or
`unknown` for older entries), `repair_reason`, the source generation run ID,
and the original block ordinal. The run-level `timing_repair` status distinguishes
`running`, `completed`, `partial`, `rejected`, `no_effect`, `skipped`, `failed`,
and `stopped`, and adds checked, candidate and attempted counts plus
`pass_completed`. An inactive attempted revision is not evidence of an applied
split; the completed job's `repaired_blocks` counts accepted repairs. Rejected
staged revisions and takes remain inspectable and are not removed automatically.
The summary also splits spending: `usage` is the second pass's own usage and
`usage_total` is the whole logical run, including first-pass synthesis. For the
blocks it touched, `effect` reports `late_cues_before`, `late_cues_after`,
`worst_lag_ms_before`, `worst_lag_ms_after` and `blocks`; once a pass has placed
every block, `remaining_late_cues` and `remaining_worst_lag_ms` describe the whole
voiceover as it then stands, before anything is assembled; a late cue is a
display cue whose start falls after the end of its block's speech. Job progress
names the pass (`Generating speech: …` then `Repairing timing: …`).

Passage regroup reports the same run-level status with group counters instead of
repair counters. A pass that examined every selected group is `completed`
(partly accepted groups are still `completed`) or `rejected` when no merge was
accepted, and `no_effect` when no group was eligible. Its own
`regroup_completed` flag is `false` when it stopped, lost the active plan or take
selection, or failed before every selected group was examined; history then
reports `partial` (with `pass_completed: false`) rather than `completed` or
`rejected`. A pass that inspected no group reports `skipped` with its reason
(no source run, changed active plan, invalid settings, not passage mode, missing
first-pass evidence, or an unavailable edited-source cut mapping). Replay
protection (`already_attempted`) is not a check and keeps the existing completed
projection.

Older legacy repair receipts may lack `repair_attempted_blocks` and
`source_block_ordinal`. Pandrator then counts applied blocks from
`repaired_blocks` and treats each non-applied staged child as its own attempt.
It does not guess that ordinal-less applied rows are duplicates: two staged rows
for one accepted split therefore cannot be distinguished from two accepted
blocks without ordinal evidence, and such receipts may report one attempt where
two were staged. Status uses the authoritative applied count, so this limitation
does not turn an applied pass into a rejection.

For timed voiceover, selected audio is mapped back through each block's source
subtitle references. Blocks sharing an `alignment_group` are concatenated
before being fitted to the shared timing window. Relevant assembly defaults:

| Setting | Default | Effect |
| --- | --- | --- |
| `synchronization_delay_ms` | `800` | Maximum allowed start delay when fitting generated speech. |
| `synchronization_speed` | `1.15` | Maximum speed-up factor used to fit a block. |
| `synchronization_slowdown_enabled` | `true` | Preserve start-delay priority, then apply proportionate pitch-preserving slowdown down to 0.9× within the remaining own-cue time. Account for incoming playback delay and the next block's start; slowdown must fit both boundaries. |
| `synchronization_sentence_gap_ms` | `100` | Silence inserted between sentence files inside one speech block, before alignment. |
| `synchronization_min_block_gap_ms` | `100` | Minimum inserted silence between independent speech blocks, including during catch-up. Reserved when fitting speech; longer pauses remain. Zero disables this minimum. No extra gap follows the final block. |
| `synchronization_trim_silence` | `true` | Trim the silence before and after each block's audio before fitting it, keeping 40 ms in front and 80 ms behind. Only the block's outer edges are trimmed; pauses between takes and inside a take remain. |
| `audio_verification_mode` | `off` | Optional signal-level checks for suspicious generated audio. |
| `sentence_silence_ms` | `250` | Narration pause after a sentence; timed subtitle blocks normally derive timing from the source instead. |
| `paragraph_silence_ms` | `700` | Narration pause after a paragraph. |

The minimum block gap shares the timing budget with speech. If the maximum
catch-up speed cannot fit both, Pandrator keeps the gap and carries the remaining
delay forward. It does not add the minimum on top of an already longer pause.

Assembly can preserve source audio, mix and duck it under generated speech, or
produce dubbing only. Export then chooses subtitle-only/text/media output,
source/translation/dual subtitle selection, SRT/VTT, soft or burned subtitles,
and audio/video codec settings. Subtitle export uses the finalized selected
revision; speech blocks never replace display cues as the subtitle source.

### Export diagnostics through MCP

`pandrator_get_session_settings` for `subtitles` reports effective source/target
profiles and per-setting origins. Origins follow builtin → global → session
context → session override → structured run override → flat run override.
Custom inherited line-length or CPS limits can disable automatic language
defaults; CJK profiles explicitly report `cjk_language_defaults_disabled` and
the settings responsible. Explicitly setting `language_defaults=true` restores
the automatic profiles. Supplied and effective limits show finalizer clamping.

Export plans freeze these origins with their settings snapshot and expose
`subtitle_review`. Plan profiles are source/target alternatives; cue counts are
available after rendering. Export results and `pandrator_list_artifacts` expose
`subtitle_diagnostics` for subtitle files and each media subtitle track, including
input/final cue counts, violating lines and cues, reading-speed violations,
maximum observed width/CPS, and invalid durations. Counts use display units and
strict greater-than limits. Invalid durations are counted separately from CPS.
Old artifacts without diagnostics report `unavailable`; historical settings
without frozen provenance report `unknown/historical_snapshot`.

## Quality-first operating defaults

For correction or LLM translation, keep 6,000 characters, 40 cues, sequential
execution, eight previous/two following context cues, and full timing unless a
measured token constraint requires otherwise. Reduce batch size before removing
context or timing. `overlap_only` is the sensible first economy step; `none` is
appropriate only when timing cannot help the task or disclosure must be
minimized. Increase concurrency only when the latency saving matters more than
cross-batch continuity and evolving glossary consistency.

Related public guidance:

- [Correction and translation](../guides/correction-and-translation.md)
- [Pronunciation and speech text](../guides/pronunciation-and-speech.md)
- [Supported formats and exports](formats-and-exports.md)
