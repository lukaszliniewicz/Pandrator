[![Download for Windows (.exe)](https://img.shields.io/badge/Download_for_Windows-.exe-2563eb?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.17.0/PandratorManager-0.9.34-windows-x86_64.exe) [![Download for Linux (.AppImage)](https://img.shields.io/badge/Download_for_Linux-.AppImage-168572?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.17.0/PandratorManager-0.9.34-x86_64.AppImage)

# Pandrator 0.17.0

**Every subtitle revision now records who made it, and a save can no longer quietly undo someone else's newer revision. A translation review service can read a translation branch passage by passage and correct only the passages it changes.**

- **Who made each revision.** A saved subtitle revision records who saved it: you in the browser, a token, a shared link, or the person or model a connected service names. The subtitle review screen shows it beside each version. Revisions made before 0.17.0 show nothing.
- **Saves no longer undo newer work.** A save prepared from an older revision is refused once a newer one exists, unless you chose that older version as the output. An earlier version added for comparison is read-only until you choose **Use this version**. A refused save keeps your edits and says why.
- **Translation branch passages.** Three new API routes let a service read a translation branch's selected translation passage by passage, with its English, list its revisions, and write corrections to some passages only. Each write is checked against the text it was made from. `GET translation-projects/{id}` reports each branch's selected translation instead of the newest.
- **Exports name their source.** Subtitle exports record the translation and revision they were made from.
- **MCP 0.9.2.** `pandrator_import_subtitles` resolves a path before checking it against the approved folders, so `..` or a symbolic link can no longer lead outside them. The subtitle passage tools return the attribution and follow the same save rule.
- **Updating.** The first start adds one column to the database, after copying it to `backups/pre-web-<date and time>` in the data folder. Pandrator 0.16 cannot open the upgraded database; to go back, restore that copy. The Manager is unchanged.

[Detailed changes](https://github.com/lukaszliniewicz/Pandrator/blob/v.0.17.0/docs/release-changes-0.17.0.md).

Includes **Pandrator 0.17.0**, **MCP 0.9.2**, and **Manager 0.9.34**. Use the Windows or Linux Manager download to install or update; the Windows launcher is unsigned. `SHA256SUMS` covers release assets. GitHub's source archives are intended for developers.
