[![Download for Windows (.exe)](https://img.shields.io/badge/Download_for_Windows-.exe-2563eb?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.20.8/PandratorManager-0.9.37-windows-x86_64.exe) [![Download for Linux (.AppImage)](https://img.shields.io/badge/Download_for_Linux-.AppImage-168572?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.20.8/PandratorManager-0.9.37-x86_64.AppImage)

# Pandrator 0.20.8

**Voiceovers closer to their subtitles, new voices, and an installation that works on an ordinary Windows computer.**

- **Subtitles of a voiceover trail far less.** Timing repair splits a passage when its words are over long before its last subtitle appears. It used to skip every passage that started late, and it did not look for the best place to split. By my calculation from 16 finished voiceovers, 62 subtitles would still be more than three seconds behind, where 107 were before.
- **The repaired voiceover is the one that gets used.** An assistant is now pointed to the repaired version when it exports. A voiceover that stopped halfway and was completed later is repaired as well.
- **New voices.** Libra-TTS speaks sixteen languages, among them Russian, Arabic and Hindi. Reverb-TTS speaks seven, Polish included, and clones a voice from a short recording (its licence allows non-commercial use only). GigaEdge adds two Russian voices, Irodori-TTS v5 Japanese, LongCat-AudioDiT2 cloning in English and Mandarin. Chatterbox can now speak Mandarin.
- **Kokoro works through audio.cpp on Windows,** without a graphics card or anything else to install, and it reads English titles, amounts of money, years and Roman numerals better. A first setup without a graphics card now proposes it.
- **Opening the downloaded Manager again works on Windows.** It used to end in "Access is denied" while the Manager or its tray icon was running. A newer download now also takes over from the running one at once. ([#247](https://github.com/lukaszliniewicz/Pandrator/issues/247))
- **The setup page works again after a restart of the computer.** Started at login, the Manager could show an empty page on Linux, and refuse every installation on Windows for lack of certificates.
- **Pandrator starts on Windows whatever the folder is called.** With some letters in the path, such as `Ł`, `Á` or `И`, it was installed and then never started.
- **A voice chosen in the first setup on Windows gets installed.** audio.cpp's models were fetched with a Python the computer usually lacks, so choosing a voice in the first setup, or updating Pandrator and audio.cpp together, failed.
- **The separate Kokoro engine installs on Windows without a C++ compiler,** and an optional engine that fails no longer takes Pandrator with it. ([#248](https://github.com/lukaszliniewicz/Pandrator/issues/248))
- **Generation results stay within a project.** On an installation with several users, someone signed in who knew the ID of a generation run could read its state and progress without having access to the project.
- **Updating.** Download Manager 0.9.37 with the links above and run it over the old one, as the Manager does not update itself. Then use **Review updates** in the Manager for Pandrator and audio.cpp. An update of audio.cpp keeps the models you have; to get a new voice, select its model there first. There is no database change after 0.20.2. Coming from 0.20.1 or earlier, the first start upgrades the database; read the [0.20.2 release notes](https://github.com/lukaszliniewicz/Pandrator/releases/tag/v.0.20.2) first.

[Detailed changes](https://github.com/lukaszliniewicz/Pandrator/blob/v.0.20.8/docs/release-changes-0.20.8.md).

Includes **Pandrator 0.20.8**, **MCP 0.9.9**, and **Manager 0.9.37**. Use the Windows or Linux Manager download to install or update; the Windows launcher is unsigned. `SHA256SUMS` covers release assets. GitHub's source archives are intended for developers.
