# Narration lengths and native splitting

Choose the TTS model before segmenting an audiobook. Pandrator groups complete
sentences within a model-specific budget. Ordinary paragraphs stay separate;
short, confidently recognised dialogue turns can share a narration block.
Chapter and scene boundaries remain separate. Most targets leave roughly 10%
below the reviewed application ceiling; Qwen and VoxCPM2 use a direct 350-character target
to reduce memory use.
These are starting policies, not measured acoustic maxima for every checkpoint,
language, voice, or speaking style. Short paragraphs can remain shorter.

## Change the length in the UI

Open **Generate audio → Settings** or **Voice and audio** to find **Length of new
narration blocks** alongside the speech model. It is also available in
**Customize workflow** and, in Advanced mode, **Speech plan → Narration settings**.
**Automatic · model default** displays the effective target and updates as you
select another model, including unsaved model choices. **Custom limit** keeps
your chosen character budget across model changes. Save with the containing
settings dialog, or **Save narration settings** in Speech plan.

When starting generation with current settings, Pandrator checks the effective
length before showing the recording preview. If it changed, untouched automatic
narration is resegmented into a new plan first; the preview uses that new plan.
The new plan keeps every block whose content did not change, with its
recordings; earlier plans remain in history. Plans with edits, annotations,
optimized text, or sound placements keep their boundaries and show an
explanation. Explicitly selected historical run settings keep their frozen plan.
Changing sentence-packing or dialogue settings still requires rerunning
**Segment narration**.

Rerunning **Segment narration**, like **Prepare speech plan**, stores the plan
again rather than starting over. Every block whose content did not change is
kept with its recordings, voice, marks and speaker-plan entry. A block with the
same words but another pause or paragraph flag is a new block, and it takes its
predecessor's recording when that recording was made from the same words with
the voice and settings it would use now. Blocks whose words changed, and blocks
cut from or joined out of others, need new audio. Version history names the
revision "Prepare speech plan again".

A block keeps its reviewed spoken form and its hand-edited text for as long as
the source has the text the block was prepared from. When the source text of the
block changes, or the source brings its own spoken form or speech markup for it,
the source wins. When the source now says the same as an edit, the block counts
as unedited from then on: a later change of the source is followed.
A pause set on a block by hand is kept too, unless the source brings its own
pause. This needs the note of the earlier pause that setting it stores. A pause
set before Pandrator stored that note, or on a block that was cut again since,
has none and goes back to the prepared pause; set it once more to keep it.
A copied project does not have the edit history, so text edited before the copy
goes back to the source text when the copy is prepared again.

Before **Segment narration** runs again, the confirmation counts the blocks that
would be written again and need new audio. The count cuts the text as the run
will, so it takes about as long on a long book; the run can be started without
waiting for it. It is the most a run can lose: a block written again with the
same words keeps its audio if the recording still fits.

**Generate audio** runs **Segment narration** first only when it has to. Each
prepared text records the settings that decided its blocks, and is reused while
those settings and its source are unchanged. Another voice, or another speech
service with the same block length, does not count as a change.

Custom limits can exceed automatic targets. Actual model input and output limits
still apply. Irodori requests that cannot be shown to fit its text window fail
locally. Changing an output-token limit is not the same as changing a text limit.

## Dialogue flow and sentence packing

In **Segment narration → Settings**, **Dialogue flow** defaults to keeping short
dialogue turns together. English, Polish, French, Dutch, Japanese and German have
their own quotation and reporting-tag rules; Polish and French also recognise
conventional dash-led exchanges. Polish dash turns require an initial capital or
quotation mark; lowercase and numeric dash lists retain paragraph pauses. French
accepts unspaced em dashes and a
guillemet that opens a short, explicitly closed exchange across paragraphs.
English quotation runs also need evidence of an exchange: a question, a speaker
tag or an explicit reply. Personal pronouns and direct address alone do not
establish a conversation: they also occur in quoted examples and advertisements.
Quoted instructions, survey answers and collections of maxims keep their paragraph
pauses when exchange evidence is absent. Ambiguous passages can still need review
or AI annotation.
Other languages use conservative, balanced
quotation rules. Unknown passages retain their paragraph boundaries. This pass
uses local punctuation rules and makes no LLM requests or speaker assignments.
Choose the project's source language to use its specific profile. **Auto** or
an unknown language uses the generic quotation rules.

With one narrator, neighbouring recognised turns can share a block if the combined
text fits all active character, word and tokenizer-byte budgets. Their written
paragraph breaks remain in the block. With casting enabled, turns stay separate
for speaker review and use the sentence pause between them. The final turn keeps
the paragraph pause. Three or more authored newlines in plain text, explicit scene
ornaments and chapter markers stop grouping. Empty EPUB metadata wrappers do not
create scene gaps.

Packing keeps complete sentences in source order until the next sentence would
exceed a budget. That sentence starts a new block and counting begins again.
An individually oversized sentence still uses the existing fallback: natural
punctuation is preferred, then conjunctions, then a whitespace fallback for Latin
text. Candidate splits aim for balanced parts, rather than a full block followed
by a tiny tail. Closing quotes stay with their punctuation; numeric commas are
not clause boundaries. CJK text requires a natural boundary and reports an error
if none fits. Existing chapter-title exemptions still apply.

**Sentence packing** is available beside the length controls and in **Segment
narration → Settings**. **Automatic** prefers whole sentences when the effective
segment limit is at or above **Whole-sentence threshold**, which defaults to
**300 characters** and accepts 1–8,192. Below the threshold, the existing compact
packing remains available. **Prefer whole sentences** and **Allow clause packing**
override the automatic threshold in either direction.

Whole-sentence packing keeps the pieces of an oversized sentence separate from
neighbouring sentences. Early tokenizer cuts inside a sentence, including at a
semicolon, are joined before checking that sentence against the budgets.
It does not let that sentence exceed the character,
word or tokenizer budget: the existing clause and whitespace fallback still
applies. Allow clause packing can combine those pieces with neighbouring
sentences when they fit. All modes retain the existing paragraph, chapter and
scene boundaries.

## Added silence and playback

Audiobook defaults are **250 ms after a sentence block**, **700 ms after a
paragraph**, and **83 ms between pieces of a split sentence**. The paragraph pause
replaces the sentence pause. Explicit pauses, including zero, take precedence.
These pauses apply between generated blocks; sentences or dialogue turns inside
one provider request retain the provider's natural pacing.

New generated takes contain the provider audio without app-added silence. Assembly
adds the selected boundary and voice-change gaps. Changing pause settings can
therefore reuse these raw takes. Playlist playback follows the assembly pause
metadata, including internal voice-change gaps; individual auditions play raw
takes. Browser playback timing is approximate, while exported PCM assembly uses
frame positions. Neither adds a gap after the last playable block. A run that
renders only some blocks (missing or stale audio) is assembled with every
block's pause, taken from the whole book, so the blocks it kept keep theirs.

Unmarked historical takes may already contain voice-change padding; they retain
that audio and are not padded internally again. Existing frozen generation runs
retain their pause settings. RVC returns an audiobook take about 20 ms shorter, at its end, which
leaves the places where the voice changes as they are. A take with several voices
whose length changes by more than 50 ms and 1 % is refused.

Voiceover uses its own cue placement, slowdown, catch-up and synchronization gap
rules. Audiobook paragraph and dialogue pauses are not applied to that workflow.

EPUB data tables can be prepared as separate row paragraphs with published
headings repeated beside their values. Those rows retain paragraph boundaries
and use the paragraph pause; a long row may still need multiple speech blocks.
Unmarked layout tables retain plain row flow. Choose table and illustration
handling before preparing the source, under **Clean source → Settings**.
See [EPUB content policies](document-ingestion.md#tables-and-illustration-text).

## Optional AI dialogue annotation

Enable **Optimize text for speech**, open **Timing & settings**, and choose
**Optional AI dialogue recognition → Dialogue only**. **Annotate only** preserves
spoken wording and is selected automatically. This uses document preparation so
the result can be reviewed before generation. Speaker identification and delivery
analysis remain separate choices. AI annotation preserves existing speech blocks;
it does not automatically regroup a reviewed plan.

**Units per model request** controls direct annotation batches (1–64 units,
default 8), with a separate 24,000-source-character batch bound. It is still an
LLM pass over the supplied text, so punctuation-based preparation is the cheaper
starting point.

Through MCP, read and patch the project's `text` settings with
`pandrator_get_session_settings` and `pandrator_patch_session_settings`.
`audiobook_dialogue_flow` accepts `auto` or `off`. Passive speech-optimization
dispatch supports `annotation_mode="dialogue"` and `annotation_only=true`, with
configurable transport batches and resumable claims. Dialogue-only results cannot
introduce speaker identities, character proposals, delivery directions or vocal
events. Existing authored controls are preserved. Read each tool's returned next
actions for claiming, submitting and reviewing the revision.

For sentence packing, patch `audiobook_sentence_packing` with `auto`, `sentences`
or `clauses`, and `audiobook_sentence_packing_threshold` with an integer from 1
through 8,192. These settings apply to newly prepared audiobook narration.

## audio.cpp 0.9.9 defaults

The following are automatic audiobook targets in characters for ordinary Latin
script text. Language-specific targets are listed below. Quantizations of the
same family share the policy. A native chunk default is a runtime splitting
preference, not necessarily a hard model input limit.

| Family | Pandrator target | Native character chunk default |
| --- | ---: | ---: |
| `audio8_tts` | 180 | 200 |
| `auk` | 270 | Not a fixed request character default |
| `breeze_tts` | 450 | 600 |
| `chatterbox` | 180 | 128 |
| `chatterbox_turbo` | 180 | 128 |
| `confucius4_tts` | 216 | Not a fixed request character default |
| `cosyvoice3` | 540 | 600 |
| `dots_tts` | 288 | 320 |
| `dramabox` | 270 | Not a fixed request character default |
| `echo_tts` | 270 | 300 |
| `f5_tts` | 270 | Not a fixed request character default |
| `firered_audio` | 270 | Not a fixed request character default |
| `fireredtts3` | 540 | 600 |
| `fish_audio` | 270 | 200 |
| `fish_drama3` | 540 | 128 |
| `gradium_phonon` | 180 | Token-based unless a character override is supplied |
| `gigaedge_tts` | 270 | Not a fixed request character default |
| `glm_tts` | 270 | Not a fixed request character default |
| `higgs_audio_tts` | 921 | 1024 |
| `index_tts2` | 270 | Not a fixed request character default |
| `inflect_v2` | 252 | 280 |
| `irodori_tts` | 72 | Not a fixed request character default |
| `irodori_tts_v5` | 144 | Not a fixed request character default |
| `kale_tts` | 270 | 400 |
| `kitten_tts` | 360 | 400 |
| `kitten_tts2` | 540 | 380 |
| `kokoro_tts` | 216 | 240 |
| `kugelaudio` | 270 | 300 |
| `lfm2_audio` | 180 | 200 |
| `lfm3_audio` | 270 | 200 |
| `libra_tts` | 180 | Not a fixed request character default |
| `longcat_audiodit2` | 180 | 200 |
| `m5_tts` | 270 | 200 |
| `plapre` | 270 | 300 |
| `magpie_tts` | 270 | 300 |
| `maya1` | 270 | 300 |
| `ming3_tts` | 270 | 300 |
| `ming3_audio` | 90 | 100 |
| `miotts` | 270 | Not a fixed request character default |
| `moss_tts_local` | 1,843 | 2048 |
| `moss_tts_nano` | 230 | 256 |
| `moss_tts_v15` | 180 | 200 |
| `moss_ttsd` | 270 | Not a fixed request character default |
| `moss_voicegen` | 180 | 200 |
| `neutts` | 540 | 600 |
| `omnivoice` | 270 | Not a fixed request character default |
| `outetts` | 230 | 256 |
| `piper_tts` | 252 | 280 |
| `pocket_tts` | 180 | Not a fixed request character default |
| `pocket_tts_small` | 180 | Not a fixed request character default |
| `qwen3_tts` | 350 | 8192 |
| `reverb` | 270 | Not a fixed request character default |
| `sanotts` | 252 | 280 |
| `soprano_tts` | 180 | 200 |
| `sopro_tts` | 270 | Not a fixed request character default |
| `supertonic` | 270 | Not a fixed request character default |
| `tiny_voca` | 360 | 400 |
| `vibevoice` | 270 | Not a fixed request character default |
| `voxcpm1` | 1,800 | 2048 |
| `voxcpm2` | 350 | 2048 |
| `voxmel_tts` | 270 | 400 |
| `voxtral_tts` | 1,152 | 300 |
| `xtts_v2` | 230 | 256 |
| `zipvoice` | 180 | 128 |
| `zonos2` | 225 | 150 |
| `zonos3` | 270 | 300 |

Voxtral also has a **240-word** automatic target, below Mistral's recommendation
of fewer than 300 words. Its default 2,048 output frames represent 80 ms each;
they are not text tokens. Pocket uses an explicit character override; its native
50-text-token fallback otherwise also splits at sentence boundaries. Confucius'
native 80-token splitter is replaced by the framework character path.

Drama 3 and Kitten TTS 2 use a 600-character application ceiling before the shared
reserve, independently of GPU memory. Their native 128- and 380-character defaults
are configurable splitting preferences. Drama's default output budget is 1,024
acoustic frames (about 48 seconds); its prompt, references and history must also
fit the configured context. Kitten retains its enforced 1,000-character chunk
ceiling. Plapre stays at 270: its default 500 audio tokens represent 20 seconds,
and upstream warns that forcing longer text into one chunk can omit speech.
These policies do not establish measured maximum durations.

Drama 3 uses 270 characters for Chinese, Japanese, and Korean.
Qwen and VoxCPM2 also use 350 characters for Chinese, Japanese, and Korean; VoxCPM1 uses 450;
Breeze 324; Higgs 270; MOSS Local 450; and MOSS Nano 45. FireRedTTS3 uses 72 for
Chinese, Japanese and Korean; Magpie uses 90 for Chinese and Korean. Supertonic uses 108 for
Japanese and Korean. Confucius uses 72 for Chinese, Japanese, and Korean.
Korean Chatterbox uses 63: its default 384 speech tokens allow only about
15 seconds at the multilingual decoder's 25 tokens per second.
The families added in 0.9.6 follow their output caps per request, since each
segment is one request: VoxMel stops at 30 seconds, ZONOS2 at about 23, M5-TTS
and LFM3-Audio at about 40. VoxMel uses 90 characters for Chinese, M5-TTS and
LFM3-Audio 108 for Chinese, Japanese and Korean, and ZONOS2 63. Cantonese
(`yue`) counts as Chinese wherever a family has a Chinese target.
Of the families added in 0.9.9, Libra could speak 96 seconds at once but slows down
with length, so it stays at 180 characters (108 for Chinese, Japanese and Korean).
LongCat's recording and speech share a 60-second window: 180 characters, 54 for
Chinese. Irodori v5 reads 1,024 tokens, four times what the earlier models take.
Irodori uses 72 characters and a 225-byte normalized-tokenizer budget: spaces
expand to a three-byte metaspace marker, and the request guard reserves BOS and
the v3 prefix within the 256-token checkpoint window. This conservative bound
can reject text that a full tokenizer would compress more efficiently.

Explicitly lower Qwen, Breeze and Drama 3 output budgets reduce their automatic character
targets. A smaller saved `text_chunk_size` also reduces automatic preparation
(except Confucius, whose default setting has different units). Custom mode
keeps the chosen character count; final request guards still apply.

## Native chunking and exceptions

For models with request-level character chunking, Pandrator supplies a chunk
budget that covers the complete compiled speech text, including inline controls.
Native `endline` mode is replaced with `tag_aware`; Confucius uses `tag_aware` to
bypass its separate token/sentence splitter. Pocket and OmniVoice receive explicit
character budgets to bypass their automatic sentence/duration paths. DramaBox's
long-form threshold is raised without changing its requested output duration.

Soprano exposes chunk size only when its session is created. Manager configures
`session_options.text_chunk_size: 65536`; externally managed servers need the
same setting. This only bypasses text splitting and does not enlarge the model's
output-frame or context window.

Kokoro uses a 90-character target for Chinese and Japanese. Ming speech routes
use 45 for CJK text. These are conservative application targets, not hard model
context limits.

F5 and OuteTTS are available for narration, with a limitation: audio.cpp 0.9.6
exposes no way to disable F5's reference-dependent splitter or OuteTTS's
context/output retry splitting. Pandrator still prepares and saves its own
segments, and uses a full-segment character budget where supported, but the
runtime may divide the text again inside one request. Its successful HTTP
responses do not report these sub-splits. Exact internal boundaries and pauses
therefore cannot be guaranteed. Use another model when precise sentence timing
or control over every internal pause matters. Existing recordings remain usable.

With other families, model-native context checks and output ceilings still apply.
Use a representative multi-sentence audition before preparing a long book,
especially after changing language, speed, reference audio, or output budgets.

Sources: [pinned model specs](https://github.com/0xShug0/audio.cpp/tree/41c1f8ffa0d13a1b7e366e30ea5fe5ab8d169d48/model_specs),
[Plapre long-text guidance](https://github.com/0xShug0/audio.cpp/blob/41c1f8ffa0d13a1b7e366e30ea5fe5ab8d169d48/docs/models/plapre.md),
[framework splitter](https://github.com/0xShug0/audio.cpp/blob/0097d365a00b52a6991ad7618f0a04e8d2935e47/src/framework/text/chunking.cpp),
[Voxtral guidance](https://docs.mistral.ai/studio/audio/text_to_speech/speech).
