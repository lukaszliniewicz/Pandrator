# audio.cpp: versions, models and what they need

audio.cpp is the program that runs most local speech models. The Manager installs it and
the models you choose. This page is for looking things up; to choose a model, begin with
[providers and voices](../guides/providers-and-voices.md).

## What the Manager installs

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

Moving to 0.9.9 keeps installed speech models, with one exception: Supertonic 3
Q8_0 is downloaded again. Its old file was mislabelled and not quantised (454 MB);
the corrected one is 193 MB and needs 0.9.9. Any other model is downloaded again
only if its receipt is missing or does not confirm its files, and the Manager asks
first. Drama 3's repository has since replaced its files with a new checkpoint
(16 to 23 GB each); Pandrator stays on the weights it was reviewed with.

## Which models need a recording or its transcript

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

VibeVoice reads only lines that name a speaker ("Speaker 1: ..."), so each block
goes as one such line. VibeVoice has no built-in voices, so it is a cloning
model: Pandrator asks for a reference recording (10 to 20 seconds is plenty) and
no transcript, and that recording keeps one voice through a book.

MagpieTTS voices keep their per-language names in the voice list, but requests
carry the speaker's own name (Aria, Jason, John, Leo or Sofia).
OmniVoice lists each tuning option once.

## Families, languages and voices

The catalogue contains 181 families and 576 packages, including the retained
legacy Kitten TTS 2 package. ZONOS3-Mini (1.2 GB) and ZONOS2 (8.8 GB) clone a voice from a reference
recording in nine languages and need no transcript. VoxMel clones English and
Mandarin voices and needs the reference's exact transcript, as does M5-TTS
VoiceClone; M5's CustomVoice checkpoint has one trained speaker. PocketTTS Small
speaks English with its built-in Alba voice or a cloned one. tiny-voca is a
20 MB English model with a male and a female voice. LFM3-Audio speaks 18
languages with a female and a male voice each and cannot clone; its LFM Open
License limits free commercial use to organisations under USD 10 million yearly
revenue. ZONOS and VoxMel have no built-in voices, so Pandrator asks for a
reference recording, which keeps one voice through a book.

Among the older families are English Phonon, seven-language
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

kale-tts-1 Nano and
Tiny are small English models with ten designed voices, eight American and two
British (Amy and Jack), and at most 510 phoneme symbols per sentence. KittenTTS 2
Mini joins the Kitten family with fifteen languages and 113 language-qualified
voices: a voice speaks only its own language, so Pandrator refuses a mismatched
pair, and Japanese text needs phonemes it cannot prepare. PocketTTS Greek is a
community fine-tune with one voice, Eleni; English voices and reference clones
from the other PocketTTS packages do not carry over. Qwen3-TTS 0.6B CustomVoice is
listed but not offered, because it keeps its GGUF files in a third party's repository.

The newest families:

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
(see [choosing a sound or music model](sound-and-music-models.md)).

Model tuning follows each family's native scalar request parameters, including
new enums, text controls and defaults. Load/session controls remain part of the
managed package configuration. The catalogue also lists new recognition,
restoration and other audio models; catalogue membership does not imply a
corresponding Pandrator workflow or acoustic verification. See the
[release](https://github.com/0xShug0/audio.cpp/releases/tag/v0.9.9).
