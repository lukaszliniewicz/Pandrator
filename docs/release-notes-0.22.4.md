[![Download for Windows (.exe)](https://img.shields.io/badge/Download_for_Windows-.exe-2563eb?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.22.4/PandratorManager-0.9.43-windows-x86_64.exe) [![Download for Linux (.AppImage)](https://img.shields.io/badge/Download_for_Linux-.AppImage-168572?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.22.4/PandratorManager-0.9.43-x86_64.AppImage)

# Pandrator 0.22.4

**Whisper no longer repeats a sentence again and again when it transcribes a long recording.**

Whisper on your own computer was given minutes of a recording at once and got stuck in a sentence. Pandrator now cuts the recording at its pauses itself. In half an hour of lectures, 2.5 of 100 words were wrong instead of 15.

- **Parakeet** is given longer pieces, cut at longer pauses, and finds the ends of sentences better.
- **The settings for pauses and for the longest piece** now do what they say for both engines.

If a transcript or its subtitles repeat a sentence, transcribe that recording again, with **Voice activity detection** switched on as it is by default.

[Detailed changes](https://github.com/lukaszliniewicz/Pandrator/blob/v.0.22.4/docs/release-changes-0.22.4.md) · [0.22.3](https://github.com/lukaszliniewicz/Pandrator/releases/tag/v.0.22.3), of the same day, has the larger list of news · [Installation guide](https://github.com/lukaszliniewicz/Pandrator/blob/v.0.22.4/docs/getting-started/installation.md)

**Updating.** Open the Manager's **Maintenance** page and use **Review update**. If your Manager is 0.9.39, or older than 0.9.15, download Manager 0.9.43 with the links above and run it over the old one. The database does not change if you come from 0.21 or 0.22.

Includes **Pandrator 0.22.4**, **MCP 0.9.16** and **Manager 0.9.43** (both unchanged). Use the Windows or Linux Manager download to install or update; the Windows launcher is unsigned. `SHA256SUMS` covers release assets. GitHub's source archives are intended for developers.
