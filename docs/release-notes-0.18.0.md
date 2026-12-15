[![Download for Windows (.exe)](https://img.shields.io/badge/Download_for_Windows-.exe-2563eb?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.18.0/PandratorManager-0.9.34-windows-x86_64.exe) [![Download for Linux (.AppImage)](https://img.shields.io/badge/Download_for_Linux-.AppImage-168572?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.18.0/PandratorManager-0.9.34-x86_64.AppImage)

# Pandrator 0.18.0

**A translation branch can be held while someone outside Pandrator reviews it, its outputs list the translation each came from, and they can be rebuilt from the reviewed translation without calling a model. Review links no longer lose a reviewer's corrections, and they show reviewers what became of their submission.**

- **Review holds.** A reviewer or a connected service can hold a translation branch while a review is under way. A live hold stops new work on the branch, except subtitle exports and a refresh that overrides it with a note, until it is released with a note. The languages page shows live holds and lets you release one.
- **Outputs and their translation.** A new route lists a branch's dub audio, dub video and subtitles with the translation each was made from.
- **Refresh from the reviewed translation.** A project operation rebuilds a branch's dub audio, video and subtitles from its reviewed translation, without any model call. It checks first and refuses what it cannot do safely, and records any hold it was allowed to pass.
- **Review links.** A link reviewer's unsent corrections survive a reload and can be downloaded and loaded back. A reviewer can see their own latest submission and, when it is rejected, the note that came with it. The page warns when the subtitle has changed since the link was made. Repeated or racing submissions and decisions no longer make duplicates or a server error.
- **MCP 0.9.3.** Four tools for holds and outputs, and a note on a rejected link submission.
- **Updating.** The first start adds two small migrations, after copying the databases to `backups/pre-web-<date and time>` in the data folder. Pandrator 0.17 cannot open the upgraded database; to go back, restore that copy. The Manager is unchanged.

[Detailed changes](https://github.com/lukaszliniewicz/Pandrator/blob/v.0.18.0/docs/release-changes-0.18.0.md).

Includes **Pandrator 0.18.0**, **MCP 0.9.3**, and **Manager 0.9.34**. Use the Windows or Linux Manager download to install or update; the Windows launcher is unsigned. `SHA256SUMS` covers release assets. GitHub's source archives are intended for developers.
