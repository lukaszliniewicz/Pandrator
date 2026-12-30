# Providers, local models, and voices

Pandrator separates providers, models, voices, and generated takes. A provider
is a configured service; a model is one of its processing choices; a voice is a
reusable identity or reference; and a take is generated audio for one segment.
Choose a model for your language and hardware, then try a short passage before
generating a whole project. The **Audio models** catalogue lets you filter by
language, provider and supported voice controls.

In **Voices**, filter by origin to find designed voices, reference recordings or
built-in speakers. **Redesign** reopens a designed voice's brief so you can
audition changes before saving a new sample.

## Local or cloud

| Provider type | Typical data it receives | Main trade-off |
| --- | --- | --- |
| Local transcription | Source audio or a processing copy | Uses local compute and storage; media stays on the host. |
| Local TTS | Speech text and local voice references | Uses local compute; larger models may need substantial RAM or GPU memory. |
| Local LLM server | Text selected for cleanup, correction, translation, or optimization | Privacy depends on the server actually being local and its own configuration. |
| Cloud LLM or translation | Submitted text, instructions, glossary, and request metadata | Convenient and often capable, but text leaves the Pandrator host and may incur cost. |
| Cloud TTS | Speech text, voice identifier, settings, and sometimes reference audio | Fast access to hosted voices; content and voice material leave the host. |

Provider readiness shows whether a service is reachable and whether a
credential is configured. Routine status and agent tools do not return the
credential value.

Installation, service advertisement, health, and a prepared voice reference are
separate checks. A Manager-installed package may not be in a service's current
model roster. Unknown health is reported as unknown, not as a stopped service.
For the audio.cpp that the Manager runs, the installed models are listed without
a refresh; a refresh replaces that list with the service's own answer for five
minutes. An external audio.cpp server lists its configured models until it is
refreshed.
For audio.cpp, a required reference belongs to the selected model's request;
Pocket's optional reference and hybrid voice mode do not mean cloning is always
required. The separate `kokoro` engine and audio.cpp's `kokoro_82m_*` packages are
different choices; see [Kokoro in two engines](#kokoro-in-two-engines).

The model chooser shows dated provider deprecation information without changing
saved settings. See [provider model lifecycle](../reference/provider-lifecycle.md)
before moving a project to another API model.

## Local component chooser

The Manager shows available compute variants, model licences, and downloads
before changing the installation.

**audio.cpp** is the main local TTS provider and the default in a fresh
workspace. Its model packages include Qwen3 TTS, Fish Audio S2 Pro, VoxCPM2,
Chatterbox, MagpieTTS, OmniVoice, PocketTTS, Voxtral TTS, FireRedTTS3, BreezeTTS 2,
Drama 3, Kitten TTS 2, Phonon, Ming, XTTS v2, Kokoro, Libra and Reverb.
Select packages in the Manager and select an installed model in generation
settings. XTTS, Silero, Kokoro, and Voxtral retain their dedicated providers.

| Component | Best suited to | Typical compute |
| --- | --- | --- |
| audio.cpp | Multiple speech model families in one runtime | CPU, Vulkan, or CUDA; model requirements vary |
| Kokoro 82M (separate engine) | Projects that already use it; new installations get Kokoro through audio.cpp | CPU, CUDA, and supported modern AMD GPUs |
| XTTS v2 | Multilingual voice cloning and fine-tuned models | CPU or CUDA |
| Voxtral 4B | Preset voices | audio.cpp, or the dedicated WGPU backend |
| Silero | Efficient regional language packs | CPU |
| CrispASR | Transcription, timestamps, and diarization | CPU, CUDA, Vulkan, or Apple Silicon |
| RVC | Speech-to-speech voice conversion | CPU or CUDA |

Hardware needs vary with model size, quantization, input length, and compute
backend. Start with the smallest model that meets the task instead of
installing the entire catalogue and hoping your SSD develops a sense of purpose.

## Switching from a compatibility provider

Standalone Qwen3 TTS, Fish S2 Pro, VoxCPM2, Chatterbox, and Magpie are
compatibility providers. Existing installations remain manageable and saved
projects keep their provider, model, voice, and takes. An upgrade also preserves
an existing workspace's inherited TTS default. Uninstalled compatibility
components are grouped under **Older engines**; ordinary speech
pickers show a compatibility provider when it is the saved selection.

To move a project, start audio.cpp with the desired model package installed,
open **Generate audio** settings, and choose **Switch to audio.cpp**. Pandrator
proposes an installed model from the matching family. Review its model and
voice, preview a representative sample, then save. If the family is not
installed, choose and install the package first.

A voice is reused only if audio.cpp already advertises that native voice or
the managed voice has a ready audio.cpp reference link. Otherwise, choose or
link the reference in the Voice Library. Old provider options and reference
settings are cleared on the switch; model IDs, quantizations, and voice uploads
are not treated as equivalent. The original component and generated takes
remain available. Changing a global or generic project service setting also
clears stale selections, so choose a valid target model and voice before
starting generation.

## audio.cpp runtime versions

The Manager pins audio.cpp **0.9.9** for Linux CPU/Vulkan/CUDA and Windows
CPU/Vulkan/CUDA, with SHA-256-verified upstream archives. Linux CPU and Vulkan
use the portable builds. Windows CUDA uses the 12.4 binary plus its bundled
cudart runtime archive. Linux CUDA uses the upstream
`audio-v0.9.9-bin-ubuntu-x64-cuda12.8-colab.tar.gz` binary best-effort: the
colab tag means it was built for Colab (CUDA 12.8), it ships without a bundled
runtime. It needs a compatible NVIDIA driver and system CUDA 12 libraries
(including cuBLAS and cuFFT), NCCL 2, and OpenSSL 3. In December 2026 I made about
280 recordings with more than 60 models on it, with an RTX 3090 and Ubuntu 24.04. Use Vulkan
when those libraries are unavailable. Staging refuses an unexpected archive layout
instead of installing a broken slot.

The Linux archives need glibc 2.38 on CPU and Vulkan and 2.35 on CUDA, measured
from their symbol versions. Before it downloads anything the Manager compares
that floor with the system's C library and stops the plan when the system is
older, naming both versions; Ubuntu 24.04, Debian 13 and Fedora 39 or newer pass
on CPU or Vulkan, and Ubuntu 22.04 and Debian 12 pass with an NVIDIA card using
the CUDA archive. On a system whose version it cannot read it warns and continues.

Kokoro, Piper, KittenTTS, Kale, Inflect, sanoTTS and ZipVoice turn text into
phonemes with eSpeak NG, which audio.cpp's builds leave out. The Manager adds
eSpeak NG 1.52 (GPL-3.0, a separate library with its notice) to every audio.cpp
installation on Windows and Linux, so nothing has to be installed on the system.

Saved model IDs, voices and generation settings stay selected. Download manifests
are independently pinned; a catalogue refresh can advance weight revisions and
require replacement downloads even when a model's name stays the same.

The catalogue contains 181 families and 576 packages, including the retained
legacy Kitten TTS 2 package. audio.cpp 0.9.6 added seven speech families.
ZONOS3-Mini (1.2 GB) and ZONOS2 (8.8 GB) clone a voice from a reference
recording in nine languages and need no transcript. VoxMel clones English and
Mandarin voices and needs the reference's exact transcript, as does M5-TTS
VoiceClone; M5's CustomVoice checkpoint has one trained speaker. PocketTTS Small
speaks English with its built-in Alba voice or a cloned one. tiny-voca is a
20 MB English model with a male and a female voice. LFM3-Audio speaks 18
languages with a female and a male voice each and cannot clone; its LFM Open
License limits free commercial use to organisations under USD 10 million yearly
revenue. ZONOS and VoxMel have no built-in voices, so Pandrator asks for a
reference recording, which keeps one voice through a book.

A voice's reference transcript goes only to models whose audio.cpp contract
reads one; Sopro, Irodori, KugelAudio, Confucius4 and the ZONOS and PocketTTS
models refuse it, and Chatterbox, IndexTTS2 and MioTTS clone from the recording
alone. VoxCPM2 uses the transcript only with its new ultimate cloning setting
on, which continues from the reference recording itself. KugelAudio keeps its
built-in voices: audio.cpp can clone with it, but the published model files leave
out the reference encoder that needs. MioTTS decodes through a separate MioCodec
file; the Manager installs it with the model (299 MB) and removes it with
the last MioTTS package.

Fish Audio S2 Pro, Breeze and Drama 3 also need the transcript when they clone, so
Pandrator asks for it before sending the recording, as it does for F5-TTS, GLM-TTS
and ZipVoice. The voice lists mark a voice whose transcript the chosen model still
needs. A project keeps its own copy of a saved voice. If that copy was made
before the transcript was reviewed and the model needs one, the next save of the
cast or narrator, or the next run, replaces it with the reviewed voice. Every other
saved copy stays as it is.

MagpieTTS voices keep their per-language names in the voice list, but requests
carry the speaker's own name (Aria, Jason, John, Leo or Sofia).
OmniVoice lists each tuning option once.

VibeVoice reads only lines that name a speaker ("Speaker 1: ..."), so each block
goes as one such line. VibeVoice has no built-in voices, so it is a cloning
model: Pandrator asks for a reference recording (10 to 20 seconds is plenty) and
no transcript, and that recording keeps one voice through a book.

Moving to 0.9.9 keeps installed speech models, with one exception: Supertonic 3
Q8_0 is downloaded again. Its old file was mislabelled and not quantised (454 MB);
the corrected one is 193 MB and needs 0.9.9. Any other model is downloaded again
only if its receipt is missing or does not confirm its files, and the Manager asks
first. Drama 3's repository has since replaced its files with a new checkpoint
(16 to 23 GB each); Pandrator stays on the weights it was reviewed with.

Speech routes added in 0.9.3 include English Phonon, seven-language
Ming 3.0 TTS, XTTS v2 and experimental English/Chinese Ming 3.0 Audio. XTTS needs
a linked WAV reference and uses the non-commercial Coqui Public Model License.
Phonon uses a preset latent voice and cannot clone a reference recording.
Besides the English 31M there is Phonon 40M, one small download (about 0.1 GB) per
language: Arabic, Dutch, Finnish, French, Hindi, Italian, Japanese, Korean, Norwegian,
Polish and Swedish, and one for English, French, German, Spanish and Portuguese
together. The 40M models are for non-commercial use (CC BY-NC 4.0). Pandrator
downloads audio.cpp's converted copies, so you need no Hugging Face account; the
[makers' own pages](https://huggingface.co/collections/gradium/phonon) ask you to
sign in.
Ming TTS accepts one conditioning mode per request: directions, a preset, basic
controls, emotion or dialect; its pace control is categorical.

The dated October 21 Kitten checkpoints add sixteen-language coverage and 124
presets. Older Kitten checkpoints keep their ten-language, 48-preset catalogue.
Irodori MeanFlow checkpoints use a four-step default; older RF checkpoints keep
forty. VocalRender Pro is score-conditioned singing and is excluded from narration
choices. RK3588 decoder/generator packages are components, not standalone voices.
Other speech packages include five Drama 3 variants,
Danish Plapre 3 in BF16/F32, and Kitten TTS 2 BF16, Q8-v2 and Q4. Existing speech packages
include Voxtral 4B TTS and French PocketTTS, alongside KittenTTS2, KugelAudio and
English/Japanese LFM2.5-Audio checkpoints. Kitten TTS 2 offers native
presets and optional cloning with a matching transcript and a 1–30 second
reference. Kugel offers preset voices. LFM's language belongs to its checkpoint:
English offers four voices; Japanese uses one built-in voice with no voice ID.
Manager installs LFM's matching backbone, encoder, vocoder and tokenizer together.
The VoiceTut fine-tune uses Egyptian Arabic (`arz`), including Arabic/English
code-switching; it does not inherit OmniVoice's general language list.

Model tuning follows each family's native scalar request parameters, including
new enums, text controls and defaults. Load/session controls remain part of the
managed package configuration. The catalogue also lists new recognition,
restoration and other audio models; catalogue membership does not imply a
corresponding Pandrator workflow or acoustic verification. See the
[release](https://github.com/0xShug0/audio.cpp/releases/tag/v0.9.9).

audio.cpp 0.9.8 and 0.9.9 add five speech families that Pandrator offers:

| Family | Languages | Voices | Licence |
| --- | --- | --- | --- |
| Libra-TTS | Sixteen, among them English, German, Russian, Arabic, Hindi and Japanese | Eight, each speaking every language | Apache-2.0 |
| Reverb-TTS | English, German, French, Spanish, Italian, Polish, Portuguese | Ready-made ones for each language, and cloning with an exact transcript | CC-BY-NC-4.0, non-commercial |
| GigaEdge | Russian | One female, one male | MIT |
| Irodori-TTS v5 | Japanese | Its own, or cloning without a transcript | MIT with ethical restrictions |
| LongCat-AudioDiT2 | English, Mandarin | Cloning only, with an exact transcript | MIT |

LongCat is offered in Q8. Its larger F16 version speaks only noise in English with
audio.cpp 0.9.9, so it is no longer offered; an installation that has it gets the Q8
version at the next change of models. OuteTTS copies a voice from a recording of
about ten seconds and Pandrator refuses one longer than twelve: with a longer one the
model reads the end of the recording before your text. XTTS v2 through audio.cpp is
not offered for Chinese, Japanese and Korean, which it speaks as gibberish there; the
separate XTTS service keeps them.

Reverb reads digits wrongly ("1984" came out as "YN84"), so Pandrator writes the
numbers, times and years of a request out as words in its seven languages. The
saved text and the captions keep their digits. Libra slows down as a passage grows,
so its passages are kept to about 180 characters. Chatterbox gained Mandarin; its
Japanese is left out because kanji need a dictionary the published package lacks.

Some new packages are listed but not offered. Chotu-TTS runs on audio.cpp's CPU
backend only, and the backend is one setting for all models of a server. The first
version of YuE2-RS-FTW-4.6B, a music model, is left out because version 2 is offered
(see [choosing a sound or music model](../reference/sound-and-music-models.md)).

audio.cpp 0.9.7 adds six families, one of them a speech one. kale-tts-1 Nano and
Tiny are small English models with ten designed voices, eight American and two
British (Amy and Jack), and at most 510 phoneme symbols per sentence. KittenTTS 2
Mini joins the Kitten family with fifteen languages and 113 language-qualified
voices: a voice speaks only its own language, so Pandrator refuses a mismatched
pair, and Japanese text needs phonemes it cannot prepare. PocketTTS Greek is a
community fine-tune with one voice, Eleni; English voices and reference clones
from the other PocketTTS packages do not carry over. Qwen3-TTS 0.6B CustomVoice is
listed but not offered, because it keeps its GGUF files in a third party's repository.

### Drama 3

Drama 3 accepts general directions, phrase delivery and vocal events through
Pandrator's speech XML and legacy pSSML. The compiler emits bracketed directions,
Drama-specific event names such as `[laughs]`, and paired phrase tags. The spoken
transcript remains unchanged. These controls guide the model; precise timing and
audible adherence still need a listening check. Linked voice samples can provide
one reference and its reviewed transcript. Cast speakers render as separate parts.
Native multi-speaker requests, previous-take conditioning and infill are not integrated.

Even the small IQ3 checkpoint is about 9.74 GiB on disk. In the audio.cpp
installation settings, **Drama 3 memory use → Disk-backed experts** selects an
eight-expert cache instead of resident expert banks. This is slower and does not
guarantee an 8 GiB GPU will fit; the backbone, audio tower and codec still need memory.
Native defaults remain the default. Drama 3 uses the Fish Audio Community License
v1.0; commercial and hosted-service use have conditions. See the
[model licence](https://huggingface.co/fishaudio/drama-3/blob/main/LICENSE).

Plapre 3 offers five Danish presets (`tor`, `ida`, `liv`, `ask`, `kaj`) and linked
reference cloning. Its CC-BY-4.0 licence requires attribution. The updated Kitten
packages retain their conditional Stellon Labs licence. Existing projects using
`kitten_tts2_q8_0` keep that ID and its original pinned weights.

## Preset voice names and languages

Preset choices show readable names while keeping the provider's voice identifier
for synthesis. For example, Voxtral's `fr_female` appears as **French · Female**,
Kokoro's `af_heart` as **Heart**, and Supertonic's `F1` as **Female 1**. The voice
library and project settings use the same metadata.

Voxtral's fifteen locale-labelled presets cover Arabic, Dutch, French, German,
Hindi, Italian, Portuguese and Spanish. Its five general presets have no
documented native language. Fresh defaults prefer a matching locale preset;
English uses the upstream general default, **Casual · Male**. Voxtral and Qwen
voices remain selectable across their model's supported languages: a preset's
language describes its voice context, not a hard synthesis restriction.
[Mistral](https://docs.mistral.ai/studio/audio/text_to_speech/speech) and
[Qwen](https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice) recommend
matching the voice language to the text for best quality.

PocketTTS's English GGUF packages bundle **Alba**, and its English safetensors
package bundles 26 voices. French GGUF packages bundle **Cosette**. Cosette also
exists in the English safetensors package; a built-in voice speaks the language
of the package that reads it.
Classic Kitten Mini 0.8 exposes its eight voices with names such as **Bella**
and **Leo**, retaining their native expression IDs. NeuTTS voices get readable
names, with undocumented per-voice language and gender left unspecified.

Fresh audio.cpp defaults follow the native declared defaults, including
Supertonic **M1**, Kitten TTS 2 **Bruno**, and NeuTTS **emily**. Explicit saved
model defaults, language defaults, voice names and project selections remain
authoritative.

## Language and capability checks

Language support differs by model and sometimes by voice. Pandrator filters
choices using capabilities reported by an installed service, but that cannot
guarantee pronunciation quality for every language pair or cloned voice.

Pandrator translates the project language into the model's
request format:

| Model family | Language sent to audio.cpp |
| --- | --- |
| Qwen3 TTS | Native names such as `German`; covers Base, CustomVoice, and VoiceDesign. |
| FireRedTTS3 | Native names such as `German`, with native `ZH_*` dialect tags preserved. |
| MagpieTTS | Language codes, preserving `ar-AE`, `ar-SA`, `ar-MSA`, and `pt-BR`. |
| Chatterbox, OmniVoice | Base language codes such as `de`. |
| Kokoro | The selected voice's phonemizer language, preserving British `en-gb` and American `en-us`. Generic English accepts either voice accent. |
| Voxtral | No request hint: pronunciation follows the text and selected preset. |
| Fish Audio S2, VoxCPM2, BreezeTTS | No language hint: these projects infer language from the input. |
| PocketTTS | No request hint: language belongs to the loaded package. The English package rejects a request to switch languages. |

An omitted hint does not add language support to a model. These contracts were
checked against the pinned audio.cpp runtime and its
[model specifications](https://github.com/0xShug0/audio.cpp/tree/v0.9.9/model_specs).

Generation failures retain the provider's explanation, model, and HTTP status.
The number of attempts fits the error, and a lower limit set for the project
still applies:

- A request the model cannot take (an unsupported language tag, an unknown
  option, a character it has no sound for) is tried once, even though audio.cpp
  labels it HTTP 500.
- When a model does not find the end of a passage, audio.cpp is asked three
  times in all, a second apart.
- When the graphics card runs out of memory, Pandrator unloads the speech
  service's models and tries once more.
- Other errors from a running audio.cpp get ten attempts with pauses of at most
  ten seconds. A service that does not answer, and online services, get longer
  and longer pauses of up to 90 seconds.

Supertonic has no sound for German, French or curly quotation marks, so
Pandrator sends it straight ones. The project's text and captions keep the
original marks.

The first preparation of narration in a language builds that language's reading
rules (numbers, dates, abbreviations). The job says so; it happens once and takes
up to a minute.

Before a large run:

1. confirm the service is ready;
2. confirm model and compute compatibility;
3. confirm the requested language is reported;
4. preview the voice or generate a short representative sample; and
5. test difficult names, numbers, abbreviations, and language changes.

CrispASR offers Whisper for broad transcription coverage and other engines for
different speed, timestamp, and diarization trade-offs. A known language is
usually safer than automatic detection for long, consistent media.

### Kokoro in two engines

Kokoro 82M can run through **audio.cpp** or in its **separate engine**. They have
the same voices, and a project keeps the one it uses.

- **Through audio.cpp** is the choice for a new installation. The download is much
  smaller, it needs no Python environment of its own, and it runs on Vulkan too, so
  on older AMD cards. On a computer without a graphics card the Manager's first
  setup proposes it for ready-made voices.
- **The separate engine** prepares English with Misaki, the library made for
  Kokoro, so rare words and homographs can come out better.

audio.cpp uses eSpeak NG for English, which reads "Mr. Darcy" with a pause and
"$4.50" as "dollar four, fifty". Pandrator therefore writes out titles, initials,
money, years and Roman numerals before it sends English text to audio.cpp's Kokoro.
Only the request changes; the text and the captions stay as written.

### Japanese with Kokoro

audio.cpp supports Japanese Kokoro with language `ja` and voices **Alpha**
(`jf_alpha`), **Gongitsune** (`jf_gongitsune`), **Nezumi** (`jf_nezumi`),
**Tebukuro** (`jf_tebukuro`), and **Kumo** (`jm_kumo`). Choose a Japanese voice;
an English voice cannot be paired with the Japanese phonemizer.

In the audio.cpp installation settings, change **Kokoro Japanese support** from
**Not installed (smaller download)** to **Add Japanese support**, select a Kokoro
package, and apply the update. Existing installations can add it the same way;
Japanese support is optional and off by default.

Japanese needs native **MeCab** to analyse the text and the **UniDic**
pronunciation dictionary. The add-on downloads about **502 MiB** and reserves
about **3 GiB** of extra disk space for one Kokoro precision, including the
download cache, prepared model and temporary dictionary extraction during
generation. Selecting both precisions requires more space. Cached downloads
are reused. These are private managed dependencies; no Python binding,
administrator access, or system MeCab configuration is needed.
The first generation after loading the prepared model can take longer while
audio.cpp extracts its resources; later requests reuse them until the model unloads.

The small upstream GGUF includes the Japanese G2P table but omits UniDic.
Pandrator verifies and retains that original model, makes a separate GGUF with
UniDic embedded, and selects it when the add-on is enabled. Its voices, tensor
bytes and precision stay intact. Disabling the add-on and applying another
update returns to the original model; previous slots remain available for rollback.
MeCab and dictionary redistribution notices are retained with the installation.
The dictionary is the pinned UniDic 3.1.0 package used by the upstream converter,
not an automatically selected newer dictionary.

For a manually managed audio.cpp server, re-exporting with
`--embed-multilingual-resources` embeds the dictionary but still requires native
MeCab. Installing Python dictionaries alone does not add them to an existing
GGUF. Linux uses `libmecab.so.2` by default, with `AUDIOCPP_MECAB_LIBRARY` as an
override. See the pinned
[Kokoro multilingual packaging guide](https://github.com/0xShug0/audio.cpp/blob/0097d365a00b52a6991ad7618f0a04e8d2935e47/tests/kokoro_tts/MULTILINGUAL_GGUF.md).

## Voice references

A voice reference should contain one speaker, little background noise or room
echo, and an accurate transcript. Keep the source and rights information with
the voice. A technically good sample is not automatically lawful or ethical to
use; obtain consent and respect model/provider voice policies.

Pandrator keeps voice samples and transcripts as their own artifacts. The
voice catalogue exposes reusable identity and provider bindings without
returning raw samples to routine list operations.

## Fine-tuned XTTS bundles

Canceling queued training stops it immediately; running training stays in
`cancel_requested` until the background job acknowledges cancellation.
Canceling a finished run preserves its outcome. Retrying failed, canceled, or
interrupted training creates a new run with the original audio, transcript, and
settings; the source artifacts must still be available.

An uploadable XTTS bundle is one flat directory containing exactly:

- `config.json`
- `model.pth`
- `speakers_xtts.pth`
- `vocab.json`

Update Pandrator and repair or update XTTS before importing if an older service
does not advertise model upload. In a project's **Generate audio** settings,
select XTTS, choose a new model ID, and upload all four files together. Nested
training directories, incomplete exports, and an existing model ID are
rejected. User models belong in managed user data, not a versioned service
source directory.

The files are sent in parts, so their size is not limited by one request. If
the upload stops, choose the same files again and it goes on from where it
was; what is left unfinished is removed after a day.

Over the HTTP API, send each file with the chunked upload (`/api/v1/uploads/init`
without a project, then its chunks), do not complete it, and give the four IDs
to `POST /api/v1/services/tts/xtts/models` as
`{"model_id": "...", "upload_ids": [...]}`. A project bundle larger than 1 GB
is uploaded the same way, completed, and imported with
`POST /api/v1/session-bundles/import` and `{"upload_id": "..."}`.

## A speech server of your own

Under **Providers & services → Speech services → External**, an administrator
chooses **Add a speech service** and enters the address of the server, with its
key if it asks for one. **Try it** shows which models and voices it lists, and
**Hear a sample** plays a sentence before anything is saved. The address may
have a path, such as `https://example.org/speech/v1`.

If a server lists models but does not say how it is asked for speech, Pandrator
asks it the way OpenAI's service is asked. Hear a sample first in that case:
servers for language models list models too, and they cannot speak.

A service has a tick only when it answered, with the time of that answer. **Does
not answer** comes with the reason. **Reset** under *Services Pandrator already
knows* takes the address, models and settings back to what Pandrator suggests
and keeps the key.

## Native and compatible cloud services

OpenAI, Google Gemini, native ElevenLabs, and compatible custom speech
endpoints can be configured where supported. Native ElevenLabs uses its own API
contract, not an OpenAI-compatible one. A third-party intermediary that exposes
an OpenAI-compatible speech API should be added as a custom provider instead.

OpenAI shuts down all its Speech API models on 6 January 2027. See
[provider model lifecycle](../reference/provider-lifecycle.md) for what to use
instead.

ElevenLabs offers `eleven_v4` for content generation and `eleven_v4_turbo` for
realtime speech. Pandrator uses native Text-to-Dialogue HTTP for v4 and collects
a complete Text-to-Dialogue WebSocket turn for Turbo, saving it as a normal take.
Both support inline delivery directions. v4 accepts stability and similarity;
the current Turbo WebSocket contract exposes stability. Style, speed and speaker
boost are rejected for these routes. v4 receives up to 100 characters of
unspoken context on either side; Turbo has no documented hidden context fields.
Requests are limited to 2,000 characters including inline tags to follow the
dialogue API's reliability recommendation. The v4 model itself advertises a
10,000-character limit. Existing older models keep their native REST route.

ElevenLabs' API list prices are $80 per million characters for v4, v3 and
Multilingual v2, and $40 for v4 Turbo and Flash/Turbo v2.5. Explicit account
pricing overrides still apply. Subscription allowances, taxes and Voice Library
multipliers can change the actual bill. See
[API pricing](https://elevenlabs.io/pricing/api).

Use your ElevenLabs API key and a voice ID available to that account. Existing
instant/professional clones may need retraining for v4; do not assume a voice is
ready merely because its ID is saved. Voice Design's creation models remain
separate from the speech-generation model. Higher MP3 bitrates and some PCM/WAV
rates require a higher subscription tier. Native v4 alignment is not yet used;
Pandrator's existing alignment workflow remains available. The newer
[WebSocket guide](https://elevenlabs.io/docs/eleven-api/guides/how-to/websockets/realtime-tdd)
documents v4 Turbo while portions of the API reference still describe v3.

Google Gemini and Vertex AI both offer `gemini-3.8-flash-tts` and
`gemini-3.8-flash-lite-tts`. Flash is the fresh-install default for expressive
audiobook narration; Flash Lite trades some acting nuance and dialect coverage
for lower cost and higher throughput. Explicit saved model selections remain
selected when upgrading.

| Gemini API model ID | Vertex model ID | Role |
| --- | --- | --- |
| `gemini-3.8-flash-tts` | `gemini-3.8-flash-tts` | Expressive narration and acting |
| `gemini-3.8-flash-lite-tts` | `gemini-3.8-flash-lite-tts` | Lower-cost, high-volume narration |
| `gemini-3.1-flash-tts-preview` | `gemini-3.1-flash-tts-preview` | Existing projects |
| `gemini-2.5-flash-preview-tts` | `gemini-2.5-flash-tts` | Existing projects |
| `gemini-2.5-pro-preview-tts` | `gemini-2.5-pro-tts` | Existing projects |

Google lists **30 January 2027 as the earliest possible shutdown date** for the
older Gemini API TTS models, rather than a guaranteed retirement date. On Vertex
[the older models end](https://docs.cloud.google.com/text-to-speech/docs/gemini-tts)
on 28 January (2.5 Flash Lite), 28 February (3.1 Flash) and 15 June 2027 (2.5 Flash
and Pro); the 3.8 models are generally available there. Language evidence is model- and route-specific:
the current Gemini API cards list Turkish and Vietnamese, while the Vertex 3.8
table omits them. Pandrator preserves the published script variants and Flash
Lite's narrower language list. See [model availability](https://ai.google.dev/gemini-api/docs/deprecations)
and [Vertex language support](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/text-to-speech/overview#languages).

For the Gemini API, configure a Gemini API key in the credential store. Pandrator
sends 3.8 requests to `POST /v1beta/interactions` with request storage disabled.
Vertex uses `aiplatform.googleapis.com`, your Google Cloud project, and either
service-account credentials or Application Default Credentials. Enable the Vertex
API and use the **`global` location** for both 3.8 models. Their speech endpoint is
`POST /v1/projects/{project}/locations/global/publishers/google/models/{model}:generateContent`.
Gemini 3.8 is available through this Vertex API, separately from the Cloud
Text-to-Speech API. See [Google's TTS guide](https://ai.google.dev/gemini-api/docs/speech-generation)
and [the Vertex setup guide](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/text-to-speech/overview).

With **Test** on the service's card, Pandrator reads the extended voice
library and stored custom voices for the configured account/project. Existing
prebuilt names such as Kore remain available if discovery fails. Library and
stored `voice_...` IDs are available only with the 3.8 models. A voice's language
and accent metadata describes its native delivery; model language support governs
which text languages can be synthesized.

In **Voice Library → Design a reusable voice**, select Gemini or Vertex as the
voice-design provider. Enter a name, language and description, then choose
**Create & save voice**. Each creation saves a new library voice immediately,
including its description, provider ID, credential/project association and
Google-generated audition. The audition has Google's own text; it is not a
reviewed recording reference. A saved voice works with both 3.8 models and remains
selectable after a restart, even when optional voice discovery is unavailable.
Switching the Google project or Gemini API key does not move the voice into the
new scope. Restore the original credentials to use it there.

Google creates one stored voice per request; Pandrator does not blindly retry an
uncertain creation. If a request is interrupted, inspect **Activity & logs** and
refresh the Google voice catalogue before creating another voice. The saved local
request retains its description and provider identity whenever Google returned it.
Google permits 200 stored designed/replicated voices per project. Stored voices
expire one year after their last use; using them renews that period. Removing a
local library entry does not delete the remote Google voice; manage remote voices
through [Google's Voices API](https://ai.google.dev/api/voices).

For Gemini, creation uses `POST /v1beta/voices` with `store=true` and the chosen
design model. Vertex creation uses `POST /v1beta1/projects/{project}/locations/global/voices`;
the creation request omits the model as required by Vertex, and is billed at Flash
TTS rates. Google supplies the audition rather than accepting custom preview text.
See [Gemini voice design](https://ai.google.dev/gemini-api/docs/voice-design)
and [Vertex voice design and billing](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/text-to-speech/voice-design).

[Voice replication](https://ai.google.dev/gemini-api/docs/voice-replication)
requires reference speech and a separate consent recording from the same adult
speaker. Creation from recordings is not integrated into Pandrator's designer;
existing replicated IDs remain usable. Stateless replication keys expire after
seven days and are not listed by voice discovery.

Both 3.8 models send speech directions in unspoken structured metadata, separate
from the transcript. Use concise delivery directions. Enable `tts_context_mode`
as `before` or `both` (Generation settings → Text context) to include accepted neighbouring text as unspoken delivery
context; this is text guidance, without audio continuity or dedicated previous/next
API fields. Momentary vocal events use tags such as `<laugh>` and `<short pause>`.
Unary output is a complete 24 kHz WAV file. Both models have an 8,192-input-token
and 16,384-output-token limit; these are not transcript character limits.

Standard unary prices in USD per million tokens are the same on the two routes:

| Model | Input through 31 Dec 2026 | Audio output through 31 Dec 2026 | Input / output from 1 Jan 2027 |
| --- | --- | --- | --- |
| Flash 3.8 | $0.50 | $9 | $1 / $18 |
| Flash Lite 3.8 | $0.50 | $6 | $1 / $12 |
| Flash 2.5 | $0.50 | $10 | — |
| Flash 3.1 Preview | $1 | $20 | — |
| Pro 2.5 | $1 | $20 | — |

At 25 audio tokens per second, output costs approximately **$0.81 per hour for
Flash** or **$0.54 for Flash Lite** during the launch period, plus text input.
Older Flash 2.5 output is about $0.90 per hour; Flash 3.1 and Pro 2.5 are about
$1.80 per hour. Older-model rows show current prices; their future availability
is subject to Google's retirement schedule. Vertex voice creation uses the Flash
TTS input/output rates for the generated audition; Google's example (220 input
tokens, 1,100 audio tokens) is about one cent at the promotional rate. No separate
voice-storage fee is documented. Gemini Developer API documentation does not
explicitly establish voice-design billing parity with Vertex.
Pandrator estimates text tokens and output duration; this is not a billing receipt.
Configured pricing overrides remain authoritative. Batch, Flex, Priority tiers,
and account credits are outside this estimate. See [Gemini API pricing](https://ai.google.dev/gemini-api/docs/pricing)
and [Google Cloud TTS pricing](https://cloud.google.com/text-to-speech/pricing).

Keep provider secrets in Pandrator's configured credential backend, an
owner-restricted secret file, or the deployment secret store. Never paste a
key into a prompt, MCP tool argument, target profile, log, or source document.

## RVC is a separate transformation

RVC converts generated speech into a trained target voice. It does not replace
the TTS stage. There are two ways to use it:

- **RVC conversion** in the menu of the Generation page converts recordings you already have: the one
  chosen for each passage, or those of the run you are looking at. The original
  stays, so you can compare the two, and another model starts from the original
  again. Passages without a recording are left out.
- **Voice conversion (RVC) in the project's voice settings** converts every new
  recording as it is made. Only the converted recording is kept.

Pandrator asks the RVC service before the first passage. If it cannot be
reached, the run stops there and says so; if it is lost on the way, the
recordings converted so far are kept. Listen for consonant loss, pitch
artifacts, noise, and identity drift before you choose a converted recording.

For how voices enter an audiobook or timed voiceover, continue with
[your first audiobook](../getting-started/first-audiobook.md) or
[your first voiceover](../getting-started/first-voiceover.md).

## MAI Voice 2.1 delivery

MAI Voice 2.1 and 2.1 Flash use the published 97-voice matrix, with a separate
model suffix for each voice ID. Requests validate styles against the selected
voice's exact list. Older `MAI-Voice-2` and `MAI-Voice-2-Flash` selections resolve
to 2.1 equivalents; saved built-in profiles refresh their old catalogue without
changing credentials or the selected voice stem. The picker uses Microsoft's locale metadata.
Leaving Azure Speech style empty omits the SSML emotion/style tag; style degree
has no effect without a style. This uses the voice's natural default delivery,
which can remain expressive or conversational. It does not request a flat
neutral mode. See [Microsoft's MAI documentation](https://learn.microsoft.com/en-us/azure/ai-services/speech-service/mai-voices).
