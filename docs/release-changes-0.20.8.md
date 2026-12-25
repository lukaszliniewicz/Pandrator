# Pandrator 0.20.8 changes

Changes since [0.20.7](release-notes-0.20.7.md).

## Updating

- **There is no database change after 0.20.2**, so 0.20.2 to 0.20.7 can open the data folder again. Coming from 0.20.1 or earlier, the first start runs the upgrade described in the [0.20.2 changes](release-changes-0.20.2.md).
- **The Manager is new (0.9.37)**, and so is MCP (0.9.9). An older Manager can run Pandrator 0.20.8, but installs audio.cpp 0.9.7, which has none of the new voices.
- **audio.cpp 0.9.9** comes with the next update of audio.cpp in the Manager. Installed speech models are kept. Two are downloaded again if you have them: Supertonic 3 Q8_0, whose old file was labelled wrongly and not reduced in size (454 MB, now 193), and Confucius4-R2T2 Q4_K_M, which has a new file (1.3 GB). A new model is downloaded once you select it.
- **The C library on Linux** needs the same version as before: glibc 2.38, or 2.35 for CUDA.

## Timing repair

- **A passage that starts late is repaired too.** A few milliseconds were enough to leave it alone, however far its later subtitles trailed. In one voiceover that kept a subtitle 12.8 seconds behind.
- **The place of the split.** Each possible place is judged by where the words would land. A sentence end still wins unless a lesser mark is clearly better timed, and a second half that would run into the next passage is not voiced.
- **Neighbours voiced again.** A split is placed where the speech before it really ends, also when that speech was voiced again and came out shorter or longer.
- **What is left.** After checking a whole voiceover, its history and the MCP answer give the number of subtitles that still trail (`remaining_late_cues`) and the worst delay (`remaining_worst_lag_ms`).
- **The result.** A finished generation operation names the run to use in `result_generation_run_id` and describes its audio in `result_coverage`; `generation_run_id` and `coverage` stay those of the original. An export plan that names the original of a repaired run warns and gives the repaired one.
- **Completing an interrupted voiceover.** The run that voices what was missing records which run it completes (`completes_generation_run_id`) and gets the repair, also for the passages it kept. A run that goes without the repair its settings ask for says why.
- **The effect**, calculated from the stored timings of 16 finished voiceovers:

| | more than 3 s behind | more than 5 s behind | takes voiced |
| --- | --- | --- | --- |
| no repair | 233 | 116 | 0 |
| 0.20.7 | 107 | 43 | 1452 |
| 0.20.8 | 62 | 22 | 1482 |

## Access

- **A generation operation and a run's coverage** are given only to those who can read the project. Someone who was signed in and knew the ID could read them before. A hidden one gets the same answer as one that does not exist.

## Speech models

- **New in the Manager and in Pandrator:** Libra-TTS, Reverb-TTS, GigaEdge, Irodori-TTS v5 and LongCat-AudioDiT2, and Mandarin for Chatterbox. Languages, voices and licences are in [Providers and voices](guides/providers-and-voices.md).
- **Speed** on an RX 480 with Vulkan, in seconds of work per second of speech: GigaEdge 0.15, Reverb 0.2, Irodori 0.2 to 0.7, Libra 0.5 to 1.6 (up to 2 for Chinese, Japanese and Korean), LongCat about 1. On a processor with four threads GigaEdge and Kokoro take about as long as the speech lasts; Reverb, Libra and Irodori take four to six times as long.
- **Reverb** gets numbers, times and years as words, because it misreads digits.
- **Listed but not offered:** Chotu-TTS, ten more languages of Phonon 40M, and four community versions of YuE 2.
- **The first setup** proposes Kokoro for ready-made voices when the computer has no usable graphics card, and Qwen3 with one.
- **An option that must be above zero** is refused at 0 before the request is sent.

## Kokoro and eSpeak NG

- **eSpeak NG 1.52** comes with every audio.cpp installation on Windows and Linux. Kokoro, Piper, KittenTTS, Kale, Inflect, sanoTTS and ZipVoice need it. It works in folders with a long path or with letters such as `Ł`.
- **English for Kokoro through audio.cpp.** Titles, initials, money, years, Roman numerals and common abbreviations are written out for the request. The saved text and the captions stay as they are.
- **The separate Kokoro engine** stays for projects that use it. On Windows the Manager fetches its Japanese part ready-made.

## The Manager

- **The setup page and installations work after a restart of the Manager.** A Manager that was started again by its installed copy, as at login, used files that were deleted a moment later. On Linux the setup page stayed empty, and on Windows every installation was refused because "no readable CA bundle" was found.
- **Speech models in a first installation on Windows.** audio.cpp's own script downloads them, and it needs Python. Pandrator's was only prepared at its first start, after the engines, so the Manager took what the computer had. On Windows that is usually a placeholder that opens the Microsoft Store, and audio.cpp ended with "exit status 9009". An update of Pandrator and audio.cpp in one go was affected too. Pandrator's Python is prepared first now.
- **A folder whose path is too long for Windows** is named before the installation. Windows did not load one of Kokoro's libraries with a path of 255 characters, and the old warning came only at a much greater length.
- **Letters in the path on Windows.** Python there reads the file that names Pandrator's folder in the system's code page, and it stopped at letters such as `Ł`, `Á` or `И`. The Manager then reported that Pandrator "did not become healthy". The folder's name now stands in a UTF-8 file.
- **Opening the downloaded file on Windows** leaves a launcher with the same content alone. A different one takes the place of the running one, which is deleted later.
- **A newer Manager takes over at once,** on Linux too. Until now the old one kept running until the next login. Pandrator and the speech engines keep running meanwhile. If the old Manager is installing something, it finishes first; open the new one again afterwards.
- **A first installation** goes on without an optional component that fails, undoes only that component's steps, and says which one is missing and why. MCP's `pandrator_get_work` lists it in `left_out`. A failure of Pandrator or of something it needs still undoes everything.
- **An engine that ends while it is being set up** is reported as stopped, with its exit code and the log to read.
