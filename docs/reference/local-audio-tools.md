# Local model navigation and audio preprocessing

Pandrator can use the installed audio.cpp runtime for model inference without installing a separate Python machine-learning environment. The managed catalogue targets audio.cpp 0.9.9.

## Finding a speech model

For audio.cpp, model controls group the catalogue by family, then meaningful variant or language, then precision. Qwen Base, CustomVoice and VoiceDesign stay separate because their voice inputs differ. Pocket models are grouped by language. Exact model IDs remain visible and are saved unchanged.

The same grouping is used in session speech settings, the full TTS settings panel, provider defaults, and the local component package list. Search includes entries inside collapsed groups. Expanding a group or entering a search does not select, install or load a model. Selecting a TTS model is distinct from installing its package.

State labels use evidence: Loaded means the runtime reports it loaded; Installed requires an installed record; Installable means a package is available. Merely appearing in a catalogue is not proof of installation. Unknown/custom saved selections are retained instead of silently replaced.

## Capabilities across providers

**Audio models** combines the audio.cpp inventory with registered local and cloud provider models, including OpenAI, Gemini, Vertex AI and Azure MAI. Filter by provider, language, licence or supported control: voice cloning, prebuilt voices, voice design, instructions, emotions or vocal events. These controls describe the current Pandrator adapter; a vendor feature that requires a separate, unsupported API is not advertised as available.

Chatterbox and Chatterbox Turbo share a family, as do the FireRed variants. Local package filters use the same capability metadata in Pandrator and the standalone Manager. Filtering does not change saved package selections.

The canonical audio.cpp metadata lives in `pandrator/logic/audio_cpp_catalogue.py` and its pinned inventory. `scripts/generate_audio_cpp_model_metadata.py` produces the Manager's standalone projection; CI checks it for drift. The provider-neutral catalogue in `pandrator/logic/model_catalogue.py` composes that metadata with canonical service defaults and provider profiles. New profiles can supply exact model metadata; unknown capabilities remain unverified. Catalogue browsing does not contact providers, load models, install packages or expose credentials.

Language coverage belongs to the exact provider, model, revision and operation.
TTS, recognition, alignment and voice design can support different languages;
Silero speech packs also have their own coverage. Regional tags and provider
aliases are retained. A searchable language entry is not a promise that every
model supports it, and undocumented coverage stays unverified.

## Qwen3 recognition and word alignment

In transcription settings, **Local model files** checks the selected model and
its companions separately from engine availability. A cached recognizer does
not establish that Silero or a word aligner is present. These checks inspect
files without downloading anything, in Pandrator's CrispASR folder and in
CrispASR's own (`~/.cache/crispasr`); compatibility and full integrity checks
still run when the model is used. Automatic selection can remain unresolved
until the source language is known.

If a compatible VAD model already exists elsewhere on the Pandrator computer,
an Administrator can choose **Existing local model file…** under **Speech
detector**. Save the path and reopen the settings to check it. The file is used
in place. WebRTC needs no model file; disabling VAD removes that requirement.

The new automatic recognition default prefers Parakeet for its supported source
languages, then Qwen when recognition and the requested timing are supported,
then Whisper. Existing explicit selections remain overrides. Automatic source
language detection uses a pinned CPU Tiny model and at most 15 seconds of source
audio; an uncertain result asks for an explicit language.

Choose **Qwen3 ASR** in a transcription stage's Recognition model control or in Quick Transcribe's Transcription service control. Select 0.6B for the smaller recognizer or 1.7B for the larger recognizer. Their pinned Q8 downloads are approximately 1.15 GB and 2.47 GB respectively.

Qwen recognition supports 30 languages, but Qwen Forced Aligner supports only 11. An aligner locates supplied words in a recording; it is not a recognizer.

For timestamped transcription, select the **source** language explicitly:

- Qwen alignment: Chinese, English, Cantonese, French, German, Italian, Japanese, Korean, Portuguese, Russian and Spanish.
- Canary CTC fallback after Qwen recognition: Czech, Danish, Dutch, Finnish, Greek, Hungarian, Polish, Romanian and Swedish. This path uses the Manager-installed CrispASR runtime; its alignment model downloads on demand.
- The remaining Qwen recognition languages do not currently have a validated timing path in this integration. Use another timed recognizer such as Whisper for subtitles in those languages, or use transcript-only TXT output in Quick Transcribe.

The translation target is not used to choose a word aligner. Unsupported timing combinations fail before normalization, vocal isolation, model downloads or inference. The existing Qwen Forced Aligner is also selectable for aligning supplied captions. Low-level transcript-only requests do not load the forced aligner.

Quick Transcribe can produce an untimed TXT result using Qwen's recognition
coverage without loading an aligner. Converting that result to timed subtitles
requires a separate, supported timed request; changing the download format does
not invent timestamps or silently rerun recognition.

Long recordings are processed in bounded chunks with original offsets retained. Automatic Qwen chunking follows the VAD setting: it uses VAD when enabled and fixed chunks when disabled. VAD requires its selected companion file unless WebRTC is selected. Token-budget, output, timestamp-bound and cancellation checks reject incomplete results rather than inventing word timing. Original transcript punctuation is restored onto safely matched word surfaces before subtitle composition.

## Vocal isolation before transcription

Open **Audio preprocessing** in the transcription settings or Quick Transcribe. Vocal isolation defaults to **Off**. The choices are:

- **BS-RoFormer**, approximately 173 MB.
- **Mel-RoFormer**, approximately 252 MB.
- **HTDemucs four-stem Q8**, approximately 62 MB. Transcription retains the
  vocals stem; the original recording remains unchanged.

Isolation reduces music around vocals. It does not reliably select one speaker from other voices, and it can damage useful speech details. Leave it off for clean recordings.

The selected model runs locally before recognition or caption alignment. Recognition and alignment use a derivative; original media remains available for playback and export. Output duration is checked against the input using a small absolute tolerance, not a percentage of a long recording. A requested preprocessing failure stops the task rather than silently reverting to untreated audio.

## Microphone voice-sample cleanup

In the voice library, open **Samples & setup**, record a sample, and enable **Clean background noise with DeepFilterNet2** before saving when needed. This checkbox defaults to off.

DeepFilterNet2 uses an approximately 9 MB model. It runs on the job worker after upload, not as a live browser filter. The worker processes at 48 kHz before the existing voice-sample normalization step. Raw uploads and provenance remain available; cleaning does not mark a transcript reviewed. A failed or cancelled save keeps the local recording available for retry.

## First-use downloads and cancellation

Only models actually requested for processing download. Model sources are allowlisted and pinned to immutable revisions, byte sizes and SHA-256 digests. Concurrent requests share a process-safe model lock; incomplete or invalid downloads are not activated. Verified cache entries are reused. Existing Manager assets may be reused read-only when they match the pinned file.

These auxiliary processing models use the workspace cache, separate from the Manager's TTS package inventory. Status inspection never downloads a model. Jobs report model preparation and processing progress and can be cancelled through the usual activity controls. Native processing has a finite timeout. Originals are not overwritten.

## Local execution and memory

Pandrator serializes native audio.cpp processing with local audio.cpp speech generation across processes. Waiting jobs remain cancellable. Automatic backend selection is treated as potentially using a GPU in the job queue, including vocal isolation and microphone cleanup.

Before GPU processing, Pandrator checks the managed audio.cpp server for resident speech models, releases only those models through the server's unload API, and verifies they are unloaded. The next speech request loads its model again. If release cannot be confirmed, processing stops with a choice to stop the speech service or select CPU. CPU processing skips GPU residency management. This coordinates Pandrator's callers; independently operated servers and clients remain outside its control.

Qwen recognition with word timing can itself require both recognition and alignment weights. Serializing jobs does not make their combined memory footprint disappear. CPU is available explicitly in Qwen's local processing settings; separation on CPU can be substantially slower than the recording's duration.

## Quality and timing limitations

Qwen may emit point-like raw word timestamps even when composed display cues
have valid spans. Recognition, alignment and separation quality vary by language,
model and recording. Check a short representative sample before processing long
recordings; successful processing does not establish transcription accuracy or
listening quality.

Primary references: [audio.cpp](https://github.com/0xShug0/audio.cpp), [Qwen3 model integration](https://github.com/0xShug0/audio.cpp/blob/main/docs/models/qwen3.md), [audio.cpp audio tools](https://github.com/0xShug0/audio.cpp/blob/main/docs/audio_tools.md), and [Qwen3-ASR](https://github.com/QwenLM/Qwen3-ASR).
