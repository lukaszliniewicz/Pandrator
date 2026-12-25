# Next release

## Installing on Windows

- **Opening the downloaded Manager again works.** It used to end in "Access is denied" while the Manager or its tray icon was running, and so did opening a newer Manager over an older one. ([#247](https://github.com/lukaszliniewicz/Pandrator/issues/247))
- **Kokoro installs without a C++ compiler.** The part it needs for Japanese is published only as source code, and an ordinary Windows computer cannot build it. The Manager now fetches it ready-made. ([#248](https://github.com/lukaszliniewicz/Pandrator/issues/248))
- **An optional engine that fails no longer takes Pandrator with it.** A first installation goes on without it, says which one is missing and why, and lets you try it again.
- **An engine that stops while it is being set up is reported as stopped,** with its exit code and the log to read. The message used to blame a timeout.

## Speech engine and voices

- **audio.cpp 0.9.9.** Installed speech models stay as they are. Only Supertonic 3 is downloaded again: its old file was more than twice as large as it should have been (454 MB, now 193).
- **New voices.** Libra-TTS speaks sixteen languages, among them Russian, Arabic and Hindi, with eight ready-made voices. Reverb-TTS speaks seven, Polish included, much faster than real time on an ordinary graphics card, and clones a voice from a short recording; its licence allows non-commercial use only. GigaEdge adds two Russian voices, Irodori-TTS v5 Japanese, and LongCat-AudioDiT2 cloning in English and Mandarin. Chatterbox can now speak Mandarin.
- **Kokoro through audio.cpp works on Windows and needs nothing else installed.** Several speech models need eSpeak NG to pronounce text, and Windows does not have it. The Manager now installs it with audio.cpp. This also covers Piper, KittenTTS, Kale, Inflect, sanoTTS and ZipVoice.
- **Kokoro through audio.cpp reads English better.** Titles, initials, money, years and Roman numerals are written out before the text is sent, so "Mr. Darcy" has no pause after "Mr." and "$4.50" is read as an amount. Your text and captions keep what you wrote.
- **A first setup without a graphics card proposes Kokoro** for ready-made voices. It used to propose Qwen3 TTS, which takes far longer than the speech lasts on a processor.
- **The separate Kokoro engine stays** for projects that use it, and no project is moved. For a new installation I recommend Kokoro through audio.cpp: the same voices, a much smaller download, and support for more graphics cards.
