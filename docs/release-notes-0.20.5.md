[![Download for Windows (.exe)](https://img.shields.io/badge/Download_for_Windows-.exe-2563eb?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.20.5/PandratorManager-0.9.34-windows-x86_64.exe) [![Download for Linux (.AppImage)](https://img.shields.io/badge/Download_for_Linux-.AppImage-168572?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.20.5/PandratorManager-0.9.34-x86_64.AppImage)

# Pandrator 0.20.5

**Preparing narration again keeps your corrections.** Until now, running Segment narration again put blocks you had edited back to the source text, and their audio had to be made again.

- **Your edits stay.** Text you corrected by hand and spoken forms you reviewed are kept, with their audio, where the source text has not changed. Where the source did change, or brings its own spoken form or speech markup, the source is used, and the old version stays in history. Pauses you set by hand still go back to the prepared ones; the audio is kept.
- **No accidental second run.** A stage that is already queued or running is not started again, for example from a second browser tab or by a quick second click. Pandrator says so, and you can wait for the job or cancel it in Activity & logs. Exports can still run side by side.
- **Cleaner subtitle files.** A caption without any text, such as one with only a speaker's name, is left out of SRT files, and the rest are numbered without gaps.
- **Updating.** There is no database change after 0.20.2. Coming from 0.20.1 or earlier, the first start upgrades the database; read the [0.20.2 release notes](https://github.com/lukaszliniewicz/Pandrator/releases/tag/v.0.20.2) first. MCP (0.9.6) and the Manager (0.9.34) are unchanged.

Thanks to Patrick Nadeau ([ValtorX](https://github.com/ValtorX)) for keeping the edits and refusing the second run, and to [leo-chen-ai](https://github.com/leo-chen-ai) for the subtitle files.

[Detailed changes](https://github.com/lukaszliniewicz/Pandrator/blob/v.0.20.5/docs/release-changes-0.20.5.md).

Includes **Pandrator 0.20.5**, **MCP 0.9.6**, and **Manager 0.9.34**. Use the Windows or Linux Manager download to install or update; the Windows launcher is unsigned. `SHA256SUMS` covers release assets. GitHub's source archives are intended for developers.
