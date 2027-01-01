# Create your first audiobook

Turn a document or pasted text into narrated audio. You will choose a voice,
prepare the text, generate and review recordings, then assemble and export the
book. Alternative recordings are called **takes**; you choose which take to use
for each passage.

For exact PDF/OCR and EPUB behavior, cleanup controls, artifacts, and
segmentation defaults, keep the
[document-ingestion reference](../reference/document-ingestion.md) nearby.

## Before you begin

Install or configure one TTS provider. **Kokoro** through audio.cpp is a lightweight
local first choice; a cloning engine such as **Qwen3 TTS Base** or **XTTS v2** needs a
usable reference voice. Preview a built-in voice or prepare a reference sample
before generating a large book.

If cleanup or speech-text optimization will use an LLM, check whether it is
local or cloud-hosted and which document text it will receive.

## 1. Create the project and import text

Create an **Audiobook** project and provide TXT, PDF, EPUB, DOCX, MOBI, pasted
text, or a reusable document from the source library. PDF quality varies:
text-native PDFs are easier than scans. For a scan, install **Text recognition**
in the Manager, under **Local components**, and review what it has read carefully.
The public-URL importer is for audio/video transcription workflows, not general
PDF or EPUB downloads.

Pandrator keeps the original source file. Cleanup produces a new,
reviewable result rather than overwriting it.

## 2. Clean and structure the document

Review the extraction baseline and diagnostics, headers, page numbers, broken
line wrapping, footnotes, OCR errors, and chapter boundaries. Prefer
deterministic cleanup for predictable patterns. Optional model-assisted cleanup
uses constrained structural edits and should be reviewed before its result
becomes the selected clean source.

PDF users should start with automatic OCR and change it only after inspecting
the native result. EPUB users should verify spine order and chapter markers,
especially in scholarly, illustrated, or unusually structured editions.

**Left out of the narration** on the cleaning page lists what nobody reads aloud,
such as the table of contents, notes, publishing details and page numbers. The
passages stand there by reason, with their place in the book. **Read it after
all** puts one back, and **Read all of these after all** a whole group. The list
belongs to texts cleaned with Pandrator 0.22.2 or later; press **Clean the text
again** to get it for an older project.

Check chapter titles and metadata now. They affect navigation and M4B chapter
markers later. Title, author, language and cover come from an EPUB unless you
write your own.

## 3. Choose the model and voice

Select the provider, model, voice, language, and any service-supported
sampling or style controls. For a cloned voice, use a clean, single-speaker
sample with an accurate transcript. Short tests reveal pronunciation,
language, noise, and pacing problems much more cheaply than a full run.

If you choose no model, a new project uses the audio.cpp speech model you
installed. With several installed, it uses the one you narrated with last, and
asks you to choose a voice first if there is none.

The project card's TTS settings list pre-built voices for the selected model
and language, including commercial providers. For compatible cloud providers,
**Concurrent TTS requests** accepts 1–8 (default 1). Higher values submit small
groups in parallel; results remain in segment order. The current group can finish
before a pause takes effect, and provider rate limits still apply.

Use the [pronunciation library](../guides/pronunciation-and-speech.md) for known
names and terms. It changes only the TTS request; your displayed source remains
readable.

## 4. Prepare narration

Segmentation creates editable speech units with pause and structure metadata.
Choose the TTS model before preparation: the default length policy groups
neighboring sentences within its narration budget, preserving paragraphs and
chapters. **Narration settings** also offers a custom character limit. Existing
reviewed plans keep their boundaries until explicitly resegmented.
In **Advanced** view, **Speech plan → Length of new narration blocks** offers
**Automatic · model default** and **Custom limit**, followed by **Save narration settings**.
See [narration lengths](../reference/narration-segmentation.md) for the model
defaults and native splitting constraints.
Read several neighboring segments aloud before generating: a boundary that is
visually tidy can still sound unnatural. Fix the text or boundary at this
stage rather than trying to repair every generated take afterward.

Optional whole-document speech optimization creates a separate speech-text
revision. Generation-time optimization can perform similar work per batch;
avoid enabling both unless you deliberately want two transformations.

### Optional character voices

For character voices, choose **Multiple voices** in the **Voices**
card. Prepare narration, annotate the prepared speech units, then assign voices
to the narrator and accepted characters in that card. Reporting clauses such as
“said Scrooge” belong to the narrator. Speaker annotation preserves the spoken
words; acting directions are optional and require a compatible model.

Open **Generation** to review underlined speaker phrases and delivery
symbols. Hover or focus a phrase to inspect its resolved voice; select text to
change its speaker, published voice, or directions. **Preview** shows
the compiled voice sequence and unsupported controls before **Save**. The
editor unlocks protected annotations when you save; automated edits still need
explicit authorisation. Existing takes and previous direction plans remain in
history. See the
[generation-controls reference](../reference/generation-controls.md) for details.

## 5. Generate and review takes

Generation creates takes for individual narration segments. Listen at chapter
starts, dialogue, difficult names, language changes, and transitions between
separately generated passages. Edit speech text or pronunciation rules and
regenerate only the affected segments. Keep a previous take when it is better;
generation does not force selection of the newest result.

Click a segment's regenerate button to choose **Regenerate** or **Regenerate
with different settings…**. Replacement takes stay in the selected output run
(or the latest run for the current plan when using Active mix). The run picker
keeps one entry for that output; each redo retains its own job record and
settings. Earlier takes remain available in the take selector. Alternate
settings apply only to the selected segments and leave the run's defaults intact.

A redo during generation temporarily pauses that run. On completion, generation
continues with segments missing a completed take from that same run, even if an
older run has already generated them.

**A passage that cannot be spoken** does not stop the book. It is marked **Not
spoken** with the reason the speech service gave, and a notice above the list
counts such passages. Change the text and use **Try again**, or **Leave out**.
If only a new recording failed, the one before stays selected.

**A recording made before its text was changed** is marked **Text changed**, or
**Pronunciation changed** after a correction in the pronunciation list. Choose
**Refresh changed audio** when you generate again, and Pandrator records these
passages, those without a recording, and those recorded with another voice or
other settings. The export page also says how many speak an older text.

To remove an experiment, choose its run in **Audio view** and select **Delete
run**. Confirmation removes that run's assembled audio, redo history and the
audio takes it made, except takes that a later speech plan or another run uses:
those stay. Other runs remain available. Stop an active run before deleting it.

If Pandrator asks about changed preparation settings, **Generate with selected
text** uses the text you already selected and the current speech settings.
The prompt explains known settings changes, source changes, or missing settings
history. Choose **Refresh text first** to rerun the listed preparation steps.
Automatic mode keeps selected text and only prepares missing steps.

Closing the browser does not stop a running job, and neither does a computer
that sleeps: the work goes on when it wakes. Reopen Pandrator from the Manager
and look at the job rather than starting a second one. The title of the browser
tab shows the progress, and **Tell me when it is done** asks the browser for a
message when work of more than a minute ends or fails. The message comes only
while a tab with Pandrator is open.

## 6. Assemble and export

Assembly follows the selected take for every segment and constructs the final
audio sequence. Listen across joins and chapter boundaries before export.
**Audio settings** offers separate pauses for regular segments, paragraphs and
clause boundaries inside a sentence. **Voice-change pause inside a segment**
adds 100 ms by default, such as between dialogue and the narrator's "X said".
Try 50 ms or zero for tighter pacing. New generation runs use this setting;
saved takes and resumed runs keep their original pacing.

The separate minimum pause at voice changes between segments is disabled by
default. The longer sentence, paragraph or clause pause wins. A manually edited
segment pause, including zero, takes priority. Fixed subtitle timings retain
their alignment. Changing only assembly pauses can reuse existing takes.
Then choose WAV, MP3, Opus, FLAC, or M4B. M4B can include chapters, metadata,
and cover art.

### Remove trailing breaths

If a voice inhales just before the next block, try **Audio settings → Remove
trailing breaths in audiobooks**. This experimental option is off by default.
Save it, select the existing generation run and audio version, then assemble
again. Listen to the **new assembly** at speaker changes and quiet endings
before exporting. Individual take playback and raw take comparisons still
play the originals. To undo the effect, switch it off and reassemble.
Neither operation needs new speech when the selected takes are available.

The detector looks for quiet, noise-like sounds separated from voiced speech
by a pause in the last three seconds of a take. It mutes a detected group with
short ramps. Take lengths, chapter positions and configured pauses stay fixed.
A take recorded in one part is checked whole; in a take recorded in several
parts, only the part after the last boundary is checked.
The detector skips blocks with authored vocal events in the saved performance
plan, such as an intentional sigh.
Ambiguous older multi-part takes, assembly rates below 12 kHz and endings such as
questions, exclamations and interruptions are skipped. Some breaths will remain.
An intentional soft sigh or whispered ending can sound like an inhale, and a
quiet sound that follows a breath almost at once, such as a whispered word, is
muted with it. Leave this off for performances where that distinction matters.

With MCP, use `pandrator_describe_parameters` to check for
`trailing_breath_removal_enabled`. Use `pandrator_patch_session_settings` with
section `audio`, the current revision, a fresh idempotency key and value
`{"trailing_breath_removal_enabled": true}`. Call
`pandrator_assemble_generation_run` with the existing run and desired audio
version, then poll `pandrator_get_work`. The completed job's
`result_summary.trailing_breath_removal` reports eligible takes, modified
takes, total muted duration including ramps and up to ten affected ranges.
Divide the start and end frames by the reported sample rate to locate them
in the assembled audio. Use `pandrator_download_artifact` to inspect the result; the file is there only when `state` is `completed`, so call again otherwise.

For an offline acoustic check from a source checkout, run
`python scripts/inspect_trailing_breaths.py take.wav` in the project environment.
Pass one or more exported mono or stereo 16-bit PCM takes at 12–192 kHz. Add
`--previews new-folder` to hear each flagged tail before and after processing.
The tool only sees the WAV, so it cannot apply the assembly's text or speaker
guards. Use single-speaker takes and keep private samples outside the checkout.

### Video books

For a video book, open **Output**, select the completed audio version, and choose
**Video book**. Start with **Reading passages** and preview 25 seconds before the
full export. Choose **Timed subtitles** to export only SRT or WebVTT; **Whole segments**
skips word alignment for a quick result. See
[video books and timed audiobook text](../reference/formats-and-exports.md#video-books-and-timed-audiobook-text)
for passage length, original wording, and presentation controls.

Keep the source document, selected speech revision, chosen takes, and exported
file as distinct review points. A successful generation job does not imply
that assembly or export has run.

## Quality checklist

- The selected clean text has no extraction or OCR residue.
- Chapter and paragraph boundaries sound intentional.
- The chosen voice supports the text language.
- Reference voice material is clean and lawfully usable.
- Difficult names have reviewed pronunciations.
- Representative generated takes were heard before the full run.
- Every segment has the intended selected take.
- Chapter joins and final metadata were checked after assembly.

For supported file types, see [formats and exports](../reference/formats-and-exports.md).
For provider and voice choices, see [providers and voices](../guides/providers-and-voices.md).
