# Next release

Changes since [0.20.8](release-notes-0.20.8.md).

- **An assistant can choose the installed speech models without a refresh.** The models the Manager installed are listed when the speech service has not been asked lately. After installing one more, its list may take up to five minutes to show it.
- **A speech model that fails is no longer tried ten times over.** An error that cannot change is tried once, a passage whose end the model cannot find three times, and a full graphics card gets one more try after the models are unloaded, with a message that says what to do.
- **OuteTTS no longer reads your voice recording aloud.** With a recording longer than about ten seconds it read the recording's last words before every passage, and short passages such as “Humbug!” failed. Pandrator now asks for a shorter recording.
- **Three things that did not work are no longer offered:** the F16 version of LongCat, which speaks noise in English (the Q8 version reads well and takes its place), and XTTS v2 through audio.cpp in Chinese, Japanese and Korean, where it speaks gibberish.
- **Your own settings of the speech server stay when you add or remove a model.** What you changed in `server.json` used to be lost with the next change of models.
- **Hindi and Japanese no longer spoil English and Chinese numbers.** The rules that turn numbers into words were kept in one folder where some languages overwrite each other's files. Each language has its own now, so the rules are prepared once more, which takes up to a minute.
- **Supertonic reads German, French and curly quotation marks** instead of failing on them. Your text and captions keep their marks.
- **The first preparation in a new language says what it is doing:** it is building the reading rules, which happens once.
- **Built-in Pocket TTS voices show the language of their package,** and 191 voices of KittenTTS, Kale and Libra now say whether they sound male or female. Their makers do not state it; I measured it from recordings and left the unclear ones open.
- **Phonon 40M:** Arabic, Dutch, Finnish, French, Hindi, Italian, Japanese, Korean, Norwegian, Polish and Swedish, one small model per language, and English, French, German, Spanish and Portuguese in one more. About 0.1 GB each and fast. For non-commercial use.
- **Music, voice separation and word timing on Linux with an NVIDIA card.** The CUDA download of audio.cpp has no command-line program, so these failed. The Manager now also installs the one from the Vulkan build (it can use the processor too). Existing installations are told an update is needed. Systems older than Ubuntu 24.04, Debian 13 or Fedora 39 still get speech, with a note.
- **Downloads show progress.** Installing speech models no longer sits at 1 %: the Manager says which model it is downloading and how far it has got.
- **Models on the command line.** `install`, `plan` and `update` take `--model` or `--add-model`, and the new `models` command lists what can be installed. A wrong name is now named first, with the closest real ones.
- **Clearer Manager messages.** `mcp-config` before the first start says to start Pandrator; `mcp-paths` says which service to start; `runtime-start pandrator` works and an unknown name is answered with the valid ones.
- **Newer model settings reach installed servers** when audio.cpp starts, without touching settings you changed. DramaBox now releases memory after each step, and Higgs uses exact prefill for copied voices.
## Assistants
- **A status check answers.** Asking once for the state of a generation now allows the usual time for a reply, where it gave up after one second on a busy computer.
- **A lost answer is looked up.** When a change times out or the connection drops, the assistant first asks Pandrator what became of it. If it was saved, the same request is sent once more and gets the normal result, provided the account still has access.
- **Large downloads.** A file that takes long to download keeps coming after the assistant has had its answer. Asking again shows how far it is, or that it is there.
## Transcription
- **A speech detector you already have is no longer announced as a download.** Pandrator also looks where CrispASR itself keeps its files.
- **An approved translation can be brought in as a file.** Importing into the translation stage keeps every caption's text, times and line breaks, links it to the source captions, and says which captions have no partner. Exports write it as it is, without laying it out again.
- **A short review list for speech plans.** Agents can list each block with its times, pauses, the reason it starts there and its doubtful places, or only the doubtful blocks.
- **Japanese quotations.** A sentence ending in 」 or 』 without 。 is no longer run into the next one when a pause of 0.4 s or more follows.
- **One settings change for every language** of a translation project, with exceptions per language. Voice (tts) settings are still changed in each language project.
## Updating
- **The database changes** (one new column, added at the first start). Once this version has opened a data folder, 0.20.x cannot open it.
## Finished dubs
- **No more peaks above full scale.** A finished dub could reach +0.9 dB after encoding and crackle on some players. Every export with speech or added sounds now goes through a last limiter, is measured, and is encoded once more at a lower level if it still peaks too high. The export records its true peak and loudness.
- **Slightly quieter.** The old limiter raised its output by about 1 dB after limiting. It no longer does, so finished dubs are about 1 dB quieter than before.
## Waiting jobs
- **Short work no longer waits behind long work.** Preparing narration and remaking up to 25 named passages go before other waiting jobs, unless those have already waited 15 minutes or belong to the same project. A running job is not interrupted.
- **Preparing speech plans in other languages** no longer waits for a voice run to finish.
