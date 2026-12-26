# Pandrator 0.21.0 changes

Changes since [0.20.8](release-notes-0.20.8.md).

## Updating

- **The database changes.** The first start adds one column to the table of jobs. 0.20.8 and older cannot open the data folder afterwards. Pandrator [makes a backup first](operations/updates-data-and-repair.md#the-first-start-after-an-upgrade).
- **The Manager is new (0.9.38)**, and so is MCP (0.9.10). An older Manager can run Pandrator 0.21.0, but offers none of the new models and shows no verdicts.
- **audio.cpp stays at 0.9.9.** On Linux with CUDA, update it once in the Manager to get the command-line program; the models you have are kept.

## Which models suit this computer

- **One list, in the Manager and under Models in Pandrator.** Models that run well come first, then those that run slowly, and the ones that do not fit are folded away. Each line says why, for example "9 times as fast as speech on an RTX 3090; uses about 4.8 GB of your 8 GB".
- **What the verdicts rest on.** I measured graphics memory and speed of 68 model packages on an RTX 3090 with audio.cpp 0.9.9, and the speed on eight processor threads for 34 of them (three converted from a slower processor). The memory must fit with 1 GB to spare, or 2 GB of ordinary memory without a graphics card. For the speed, a card with 8 to 16 GB counts as a third of an RTX 3090 and a smaller one as a fifth, so read it as an estimate. Another version of a measured model gets an estimate from the difference in size. A model I have not measured says so, and so does one I tried only with a graphics card. A model that added or lost words while reading a test passage says in which language, and comes after the others (M5-TTS and GLM-TTS, for example).
- **Filters** by language, by voice (ready-made, copied from a recording, described in words) and by name. What you select stays selected when you change them.
- **Gender of 191 built-in voices** of KittenTTS, Kale and Libra. Their makers do not state it, so I had each voice read a sentence and measured its pitch. The unclear ones say nothing.

## The Manager

- **Updates.** The Maintenance page shows the installed versions of Pandrator and the Manager and whether there are newer ones. Pandrator leaves out the components that are up to date. A few engines, such as Kokoro and VoxCPM, are always taken from the newest state of their project, so for those it offers to look. The Manager looks when a page asks and keeps the answer for twelve hours.
- **Progress.** An installation names the file it downloads, how much has arrived and how long the rest will take. Installing speech models no longer sits at 1 %.
- **Engines that install themselves.** Kokoro and some other engines download their own packages at their first start. Meanwhile the Manager's page got no answer to anything and stood still: 11 minutes in my trial on Linux, 15 on a Windows laptop. It now says how much the engine has written so far and moves the bar with it, **Cancel safely** ends it within seconds, and a slow installation is no longer given up after half an hour while it still writes files.
- **A cancelled installation** says what happened and offers **Try again**. On Windows it no longer leaves pip's unpacked packages in your user folder, a gigabyte in my trial with Kokoro.
- **An engine that could not be installed** gets a panel of its own with the reason, **Try again** and **Download diagnostics**. Pandrator is installed all the same. Before, there was a message without a way to get the log.
- **A lost connection to the Manager** is named as such, and the page goes on when the Manager answers again. If only one part cannot be read, the rest of the page keeps working.
- **Failures in words:** no connection, a full disk, a file held by another program, a damaged download. The failed plan can be opened again for review.
- **Downloads.** A dropped connection is tried three times. A model's download is given up only after ten minutes without new data or after 24 hours in all, where it used to end after two hours. Models that had arrived are kept in `Pandrator/downloads` for up to 14 days and used by the next attempt; what is older goes when the Manager starts or finishes an installation.
- **Two versions of one model.** With two installed versions that share files, such as KittenTTS in Q4 and Q8 or PocketTTS in Q8 and full precision, the next update of audio.cpp failed with "File exists". It takes both over now.
- **Disk space.** An installation that cannot fit is refused before it starts, with the amount needed and the amount free. The figures for Pandrator and the separate Kokoro were too low: measured on Windows, Kokoro takes 6.5 GB. When space is only just enough, there is a warning, and also when an engine that is already installed is replaced, since part of it is there.
- **Linux with CUDA.** audio.cpp's CUDA package has no command-line program, which music, voice separation, cleaning and word timing need. The Manager installs the one from the Vulkan package beside it; it uses the graphics card through Vulkan, or the processor. It needs glibc 2.38 (Ubuntu 24.04, Debian 13, Fedora 39); older systems still get speech, with a note.
- **Settings a model needs** reach a server that is already installed when it starts, without touching settings you changed. DramaBox releases memory after each step, and Higgs uses the exact way of reading a copied voice.
- **Your own settings** in audio.cpp's `server.json`, such as the number of threads, stay when you add or remove a model or update. They were lost before.
- **Everything in the folder you chose.** Pandrator's packages (1.7 GB) and the model that finds sentences (0.6 GB) went into your user folder, on Windows on drive C:, whatever folder you had chosen. New installations keep them in their own folder, and so do existing ones on another drive. On the same drive the packages stay where they are, so that they are not downloaded again.
- **Command line.** `install`, `plan` and `update` take `--model` or `--add-model`, and `models` lists what can be installed. Without `--yes`, a command prints a short summary and changes nothing; `--json` gives the whole plan. `--wait` prints what is being done, and the command ends with an error code when it fails. A misspelt name is answered with the closest ones.
- **Tray.** "Open Pandrator" starts it first when it is stopped, and a notification says if that fails.
- **Uninstalling with your data** says how many projects and how much is deleted. If Windows cannot move a folder because a program has it open, the Manager waits up to 20 seconds, then puts everything back and says so. Before, it could leave an installation half removed. The page also says that the removal goes on without it; it used to stand at "queued" for good.
- **NeMo's text normalization on Linux** installs without a C compiler: Pandrator's lock uses a small stand-in for `cdifflib`, which has no ready-made Linux package.

## Speech

- **Attempts.** An error that will not go away is tried once, a passage whose end the model does not find three times, and a full graphics card once more after the models are unloaded. The message says what to do.
- **Installed models stay available.** The list of models the Manager installed was forgotten five minutes after a refresh, and choosing one then failed for assistants.
- **OuteTTS.** With a voice recording longer than about ten seconds the model reads the recording's last words before every passage, and short passages failed on audio.cpp's length limit. Pandrator refuses a recording over twelve seconds and says why.
- **No longer offered,** because the result is not speech with audio.cpp 0.9.9: LongCat's F16 version (its Q8 version reads well and takes its place at the next change of models), and XTTS v2 through audio.cpp in Chinese, Japanese and Korean. The separate XTTS service keeps those languages.
- **Reading rules for numbers and dates.** NeMo gives some languages' files another language's name, so Hindi could replace English rules and Japanese Chinese ones. Each language has a folder of its own now, and its rules are built once more at the next preparation, which takes up to a minute.
- **Finding sentences without the model.** When the sentence model cannot be loaded, rules find the sentences. With audio.cpp and some other services these were the English rules for every language, so a Polish or German sentence ended after "prof." or "z. B.".
- **Supertonic** gets plain quotation marks in place of German, French and curly ones, on which it fails. Your text and captions keep theirs.
- **The first preparation in a language** says that it is building the reading rules, and does so in a process of its own, so that nothing else stands still.
- **Pocket TTS voices** show the language of their package.

## Preparing a text

- **The first preparation says what it waits for.** It downloads a model that finds sentences (556 MB, once). It did so without a word, and the estimated time left grew from 5 to 10 to 15 minutes. The download is now shown as it arrives, the progress follows the text, and the estimate counts down.
- **Cancel** ends the preparation at once, also during that download. The stage says "Canceling..." until the work has ended, where it went on saying "Running".
- **Installed engines are counted.** Pandrator's home page could say "0 local components detected" while Kokoro was running.

## New models

- **Phonon 40M** reads Arabic, Dutch, Finnish, French, Hindi, Italian, Japanese, Korean, Norwegian, Polish and Swedish with one model per language, and English, French, German, Spanish and Portuguese with one more. Each has one ready-made voice and about 0.1 GB. Licence: CC BY-NC 4.0.
- **YuE2-RS-FTW-4.6B v2** for songs, as Q8 (5.6 GB) and BF16 (9.5 GB). Licence: CC BY-NC-SA 4.0. It starts from its makers' settings. ([#252](https://github.com/lukaszliniewicz/Pandrator/issues/252))
- **Inference steps for music.** YuE2 and MiniMax-H3 ignored the number of steps you chose, because it was sent under a name audio.cpp does not know. Songs made with the default number stay as they were.

## Translations and speech plans

- **Importing an approved translation** into the translation stage keeps the text, times and line breaks of every caption and links them to the source captions. Exports write it as it is.
- **A review list** gives each block of a speech plan with its times and pauses, why it starts there and what is doubtful about it, or only the doubtful blocks.
- **Japanese quotations** that end in 」 or 』 without 。 are no longer joined to the next sentence when a pause of 0.4 seconds or more follows.
- **One settings change for all languages** of a translation project, with exceptions for single ones. Voice settings are still changed in each language, because voice files belong to a project.
- **A speech detector that is already there** is no longer announced as a download.

## Finished dubs

- **Peaks.** A finished dub could reach +0.9 dB after encoding. Every export with speech or added sounds goes through one last limiter at -2 dBFS, which also counts the peaks between samples. The file is then measured and encoded once more at a lower level if it still peaks above -0.5 dBTP. The export records its true peak and loudness.
- **About 1 dB quieter.** The old limiter raised its output again after limiting.

## Waiting jobs

- **Short work first.** Preparing narration and voicing up to 25 named passages go before other waiting jobs, unless those have waited 15 minutes or belong to the same project. A running job is not interrupted.
- **Speech plans in other languages** are prepared beside a running voice generation.

## Assistants (MCP 0.9.10)

- **A lost answer is looked up.** When a change times out or the connection drops, the MCP server asks Pandrator for up to 12 seconds what became of it, and returns the saved result.
- **A status check** without waiting gets the usual time for a reply; it gave up after one second on a busy computer.
- **Large files** go on downloading after the answer. Asking again tells how far it is.
