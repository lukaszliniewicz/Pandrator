# Pandrator 0.16.1 changes

Changes since [0.16.0](release-notes-0.16.0.md). The speech engine moves to audio.cpp 0.9.6, every speech family in the catalogue was checked against audio.cpp's own specifications and documentation, and Patrick Nadeau's contributions [#176](https://github.com/lukaszliniewicz/Pandrator/pull/176), [#177](https://github.com/lukaszliniewicz/Pandrator/pull/177) and [#179](https://github.com/lukaszliniewicz/Pandrator/pull/179) are merged.

## Updating

- **Manager 0.9.33 is a separate download.** The Manager does not look for a new version of itself. Download it from the release and run it over the old one: it updates Pandrator to 0.16.1 and audio.cpp to 0.9.6. The new speech models need audio.cpp 0.9.6, which only Manager 0.9.33 installs.
- **No database migration.** 0.16.0 and 0.16.1 open the same library. From 0.15, the first start upgrades the database one way, as described in the [0.16.0 changes](release-changes-0.16.0.md#upgrading).
- **No speech model is downloaded again.** Of the 413 packages already in the catalogue, only Orukeet and the Qwen3 forced aligner change files, and the Manager compares file digests, not revisions. Drama 3 stays on the weights it was reviewed with; its repository has since replaced them with a new checkpoint of 16 to 23 GB per file.

## audio.cpp 0.9.6 and new speech models

The Manager installs audio.cpp 0.9.6 on Linux and Windows, for CPU, Vulkan and CUDA, from the upstream archives pinned by SHA-256. The catalogue grows to 152 families and 480 packages. Each new model was run on a 0.9.6 server through Pandrator's own request builder, ZONOS2 excepted (its file is 8.8 GB).

- **ZONOS3-Mini** (1.2 GB) and **ZONOS2** (8.8 GB) clone a voice from a reference recording in nine languages and need no transcript.
- **VoxMel** (English, Mandarin) and **M5-TTS VoiceClone** clone from a recording and its exact transcript; the server refuses a recording without one, so Pandrator checks first. M5's CustomVoice checkpoint has one trained speaker.
- **PocketTTS Small** speaks English with its built-in Alba voice or a cloned one.
- **tiny-voca** is a 20 MB English model with a male and a female voice.
- **LFM3-Audio** speaks 18 languages, each with a female and a male voice, and cannot clone. Its LFM Open License limits free commercial use to organisations under USD 10 million yearly revenue.

ZONOS and VoxMel have no built-in voices and speak in an unconditioned voice without a reference, so Pandrator asks for a recording, which keeps one voice through a book. Each block is one request, so the narration targets follow each model's output limit: 270 characters for VoxMel, M5-TTS and LFM3-Audio, 225 for ZONOS2, smaller for Chinese, Japanese and Korean. On the server, 476 characters of English came back whole from each model tested, as 21 to 28 seconds of speech. Cantonese now counts as Chinese for these targets.

ZONOS2, ZONOS3 and LFM3-Audio ship several model files each; the Manager refused them before and now installs them by their exact reviewed layout.

## Speech models that now work

- **MioTTS** has never generated from a Manager install: it decodes through the separate MioCodec model, and without its path the server looked in the converter's scratch folder. Installing any MioTTS package now installs and verifies MioCodec Q8_0 (299 MB), the server is pointed at it, and an install that has MioTTS without the codec gets it on its next update.
- **VibeVoice** has failed on every request since it was added in September. audio.cpp reads only lines that name a speaker ("Speaker 1: ...") and drops any other line; Pandrator sent plain text. Each block now goes as one such line. VibeVoice has no built-in voices, so it is now a cloning model: Pandrator asks for a reference recording, which keeps one voice through a book, and no transcript. On a 0.9.6 server the voice followed each reference (195 Hz output for a 204 Hz reference, 140 Hz for 144 Hz), and references of 13.8 and 19.2 seconds gave the same 13 to 15 seconds of speech for three sentences. Without a linked recording Pandrator says so before the request.
- **MagpieTTS** voices keep their per-language names in the voice list, but requests now carry the speaker's own name (Aria, Jason, John, Leo or Sofia). audio.cpp 0.9.6 refuses the full name.
- **Fish Audio S2 Pro** refuses a reference recording without its transcript, so Pandrator asks for one before the request, as it does for F5-TTS, GLM-TTS and ZipVoice.
- **The transcript goes only to models that read it.** A voice's reference transcript is sent only to models whose audio.cpp specification lists it. PocketTTS Small, ZONOS3, Sopro, Irodori, KugelAudio and Confucius4 refused it as an unknown option, so cloning any of them with a voice that had a transcript failed every time. VoxCPM2 still gets it: its new ultimate cloning setting continues from the reference recording and reads the transcript, and Pandrator says before the request when the setting is on and the voice has none.
- **MOSS-TTS v1.5** gets English or Chinese instead of a language code it does not understand, and Irodori's voice description goes in the field its specification names.
- **KugelAudio** keeps its four built-in voices. 0.9.6 can clone with it, but none of the published files carries the reference encoder that needs.

## Licences and capabilities

- **Every offered speech model names its licence.** 31 families showed "Not verified", so the commercial-use filter could not help with them. Each now names the licence the authors put on the weights, read from their own model cards and licence files. Echo-TTS, ZipVoice, OuteTTS and three Habibi checkpoints are non-commercial; Higgs TTS 3 (with its free Creator Use Grant), IndexTTS2 and 2.5, NeuTTS-2E, Dramabox, LFM2.5-Audio and VibeVoice allow commercial use only under conditions. Five Habibi dialect checkpoints and Piper Lessac stay "unknown": their own sources contradict each other.
- **Transcript requirements.** F5-TTS (with the Habibi checkpoints), GLM-TTS and ZipVoice show the transcript as required, which Pandrator already enforced; DotTTS, VoxCPM1, Higgs and FireRedAudio show it as recommended. No speech model shows it as "not verified" any more.
- **Tuning controls.** OmniVoice listed four settings under two names each, and a request with both fails; Supertonic listed two speed controls. Each is now offered once, and a value saved under either name still applies. MioTTS no longer offers best-of-N, which needs a speech recognition model the Manager does not install, and IndexTTS2.0 no longer offers turning text normalisation off, which it refuses. Settings that apply only to streaming are gone everywhere, since Pandrator renders whole blocks; a saved value is ignored rather than failing the request. Defaults that depend on the language or template (FireRedTTS3 and MagpieTTS text chunks, FireRedTTS3 Instruct guidance) say so instead of showing one number. Controls that belong to another task are not offered for speech either: LFM2-Audio's and LFM3-Audio's transcription and speech-to-speech settings, and the reference-only encoding of ZONOS and VieNeu, which returns no audio. ZONOS3-Mini offers its reference mode only with the raw-reference package, which installs the two encoders it needs. Settings that audio.cpp requires to be positive (speeds, temperatures, step counts and others in 15 families) refuse 0 before the request instead of failing on the server.

## Exports, media and Windows

- **The Output page names the audio version an export will use** ([#179](https://github.com/lukaszliniewicz/Pandrator/pull/179)). With no run chosen, it shows the run, assembly time and plan revision the export will take, or every candidate, newest first, when there are several. An export binds to the version its plan names. A session whose only audio predates assemblies names that audio instead of saying there is none, and every candidate the page asks you to remove has its row, however many exports the session holds. `GET /api/v1/sessions/<id>/export-audio` and the `export_audio` field of export plans carry the same answer, and MCP's `plan_export_variant` passes it through.
- **Media launches have time limits** ([#177](https://github.com/lukaszliniewicz/Pandrator/pull/177)). A hung FFmpeg or FFprobe costs one task instead of the whole job: probes take a 60-second deadline, analysis passes the input's duration plus an allowance, and renders inside cancellable jobs keep no deadline.
- **Long data folders on Windows** ([#176](https://github.com/lukaszliniewicz/Pandrator/pull/176), fixes [#172](https://github.com/lukaszliniewicz/Pandrator/issues/172)). With long paths off, a Windows path holds at most 259 characters, so the data folder may be at most 55. Pandrator warns at start when it is longer, without refusing to start, and a job that fails on such a path names the data folder and the limit instead of a bare FileNotFoundError.

## Speed

- **The page of blocks asks once whether saved block voices apply.** With a custom speech endpoint, asking for every block was most of the page. On a 925-block book every page took 4.4 s instead of 20.2 s, and the first page 0.42 s instead of 1.79 s.

## Manager 0.9.33

- Installs audio.cpp 0.9.6, the multi-file ZONOS and LFM3-Audio layouts, and MioCodec with MioTTS.
- **Stops while the Doctor checks a large database.** The Doctor's database check could take minutes on a library of several gigabytes, and stopping the Manager waited for it. The check now gives up when the Manager stops and reports that it did not finish, and a second Doctor request shares the running check instead of starting another.

## For developers

- **SQLAlchemy 2.1.** The query that picks a run's takes now states that its subquery is uncorrelated, which 2.0 assumed and 2.1 refuses to guess, so Pandrator runs on both. The cap moves to below 2.2.
- **MCP 0.9.1.** The audiobooks and dubbing guides and the workflows skill explain the export audio version and how to resolve a candidate with no run.

Pandrator **0.16.1**, MCP **0.9.1** and Manager **0.9.33**.
