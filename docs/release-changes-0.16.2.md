# Pandrator 0.16.2 changes

Changes since [0.16.1](release-notes-0.16.1.md). The speech engine moves to audio.cpp 0.9.7, which brings local speech back to Linux systems older than glibc 2.43, and the Manager learns to check that before it installs.

## Updating

- **Manager 0.9.34 is a separate download.** The Manager does not look for a new version of itself. Download it from the release and run it over the old one: it updates Pandrator to 0.16.2 and audio.cpp to 0.9.7.
- **No database migration.** 0.16.0, 0.16.1 and 0.16.2 open the same library. From 0.15, the first start upgrades the database one way, as described in the [0.16.0 changes](release-changes-0.16.0.md#upgrading).
- **Installed speech models are not downloaded again.** No package already offered changes its files. Many record a newer revision of the same files, and the Manager compares file digests, not revisions. The exception is a model whose receipt is missing or does not confirm its files: the Manager lists it with its size and asks before downloading it again.

## Linux and glibc

audio.cpp 0.9.5 and 0.9.6 built their Linux archives against glibc 2.43, which only the newest distributions have (Fedora 44, Ubuntu 26.04). With 0.16.1, local speech therefore could not start on Ubuntu 24.04, Debian 13 or Fedora 39 to 43: an update was rolled back to the previous audio.cpp, and a new install had no local speech.

- **audio.cpp 0.9.7 needs glibc 2.38** for its CPU and Vulkan builds (Ubuntu 24.04, Debian 13, Fedora 39 and newer) and **2.35 for CUDA**, so the CUDA build also runs on Ubuntu 22.04 and Debian 12.
- **The Manager checks before it installs.** Each Linux archive records the glibc it needs, measured from the archive itself, and the Manager compares it with the running system before it downloads or stops anything. On an older system the plan stops with both versions named; when the version cannot be read, the Manager warns and carries on. Windows is not affected.

## New speech models

The catalogue moves to audio.cpp 0.9.7: 158 families and 501 packages. Each new model was run on a 0.9.7 server through Pandrator's own request builder.

- **kale-tts-1 Nano and Tiny** speak English with ten built-in voices: Amy and Jack are British, the others American. Apache-2.0. The model reads at most 510 phonemes per sentence, so Pandrator narrates in segments of 300 characters.
- **KittenTTS 2 Mini** speaks fifteen languages with 113 voices, each named with its language (`en.eleanor`, `de.diana`). Apache-2.0. A voice speaks only its own language: Pandrator refuses a voice of another language before the request, naming both, instead of failing on the server. English defaults to Eleanor. Japanese is not offered; the model needs phonemes prepared elsewhere for it.
- **PocketTTS Greek** speaks Greek with the voice Eleni. CC-BY-4.0. A request without a voice or reference recording now sends the model's default voice; 0.9.7 refused it otherwise.
- **KittenTTS Mini 0.8** keeps Leo as its default voice and English as its only language.
- **Not offered:** Phonon 40M, whose CC-BY-NC-4.0 weights upstream gates behind access conditions, and Qwen3-TTS 0.6B CustomVoice, whose weights live in a third party's repository. The model catalogue still lists Phonon 40M, now with its own licence and languages (French; English, French, German, Spanish and Portuguese), so the commercial-use filter no longer shows it as permitted.

## Speech requests

- **MOSS VoiceGen refuses seed 4294967295.** Its request spells that seed as `-1`, which audio.cpp 0.9.7 reads as "pick a random seed". Every other seed works as before.

## Workflow plans

- **A plan that would generate speech and then export is refused** (`export_excludes_generation`). Generation inside a plan stops at takes, and an export uses assembled audio, so such a plan synthesised every block and then exported the audio assembled earlier (or the run it named), or failed after the synthesis when there was none. Only the MCP creates these plans, and `plan_workflow` continues from the session's state by default, so asking for an export could start a full regeneration it never used. The refusal says how to export the audio already there (a direct export, `continuation=false`), or to generate first and then export that run directly.

## Manager 0.9.34

- Installs audio.cpp 0.9.7, after the glibc check above.
- **`pandrator-manager update --component ID` keeps the component's settings.** It built each component from scratch, so audio.cpp's update failed with "The manager could not complete the request". It now starts from the settings the Manager stores (compute, quantization and model selection) unless the command gives them, and a request without a model selection is answered with a message that says how to select models. The plan is tied to the configuration those settings came from, so a change made elsewhere in the meantime is reported as a conflict instead of being overwritten.
- **Stored settings that no longer work no longer hide every component.** When a component's stored settings cannot be used on this machine any more (a GPU backend that went away, a model the Manager no longer offers), the component list, and with it the Manager page, `pandrator-manager list` and updates of other components, failed. That component now shows the reason as a problem, and planning those settings is still refused.
- **An update that downloads installed models again asks first.** When installed models' files differ from the versions the Manager pins, or their receipts are missing so they cannot be checked, the plan lists each model and the total size and asks before it starts. The Manager page and the in-app dialog show it as they show other confirmations.

## Known issue

- **Chatterbox** on audio.cpp can start failing every request after a few requests with a reference recording, until the local speech server restarts. This was already so with 0.16.1, and a fixed seed does not repeat the same audio over the server's life. Reported upstream as [0xShug0/audio.cpp#1494](https://github.com/0xShug0/audio.cpp/issues/1494).

## For developers

- `scripts/audio_cpp_glibc_floor.py <archive> ...` measures the highest glibc symbol version any ELF file in an archive imports; run it whenever the audio.cpp pin changes, and a test requires every Linux asset to carry its floor.

Pandrator **0.16.2**, MCP **0.9.1** and Manager **0.9.34**.
