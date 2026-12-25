[![Download for Windows (.exe)](https://img.shields.io/badge/Download_for_Windows-.exe-2563eb?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.20.6/PandratorManager-0.9.35-windows-x86_64.exe) [![Download for Linux (.AppImage)](https://img.shields.io/badge/Download_for_Linux-.AppImage-168572?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.20.6/PandratorManager-0.9.35-x86_64.AppImage)

# Pandrator 0.20.6

**Pandrator keeps working when the disk is busy.** On a slow or heavily used disk, jobs could stop after their work was done, saved changes were reported as failed, and pages took up to a minute and a half to open.

- **Saving no longer holds everyone up.** Pandrator used to lock its database until the disk had answered. Now only the save itself waits for the disk, and what it reports as saved still survives a power cut, as long as the disk itself works.
- **Jobs wait their turn.** A job waits up to two minutes for a busy database, and a finished job is recorded as finished. If it has to give up, it says why.
- **Adding languages is much faster.** Adding five languages to the project of a long recording blocked everything else for three minutes. On the same computer it is now 14 to 21 seconds.
- **Slow is not broken.** The Manager used to restart Pandrator's services when they missed three checks, which stopped their jobs. It now shows them as "Slow to answer" and waits two minutes. After an automatic restart, the service's card shows when it happened and why.
- **No needless Segment narration.** Generate audio used to segment the whole book again even when nothing had changed. It now does so only when the text or a setting that affects the blocks has changed, or when it cannot tell for a book prepared with an earlier version. Before you run it again yourself, Pandrator counts the blocks that would lose their audio.
- **Updating.** Download Manager 0.9.35 with the links above and run it over the old one, as the Manager does not update itself. There is no database change after 0.20.2. Coming from 0.20.1 or earlier, the first start upgrades the database; read the [0.20.2 release notes](https://github.com/lukaszliniewicz/Pandrator/releases/tag/v.0.20.2) first.

Thanks to Patrick Nadeau ([ValtorX](https://github.com/ValtorX)) for both changes to Segment narration.

[Detailed changes](https://github.com/lukaszliniewicz/Pandrator/blob/v.0.20.6/docs/release-changes-0.20.6.md).

Includes **Pandrator 0.20.6**, **MCP 0.9.7**, and **Manager 0.9.35**. Use the Windows or Linux Manager download to install or update; the Windows launcher is unsigned. `SHA256SUMS` covers release assets. GitHub's source archives are intended for developers.
