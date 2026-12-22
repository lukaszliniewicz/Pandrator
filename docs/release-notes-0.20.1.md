[![Download for Windows (.exe)](https://img.shields.io/badge/Download_for_Windows-.exe-2563eb?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.20.1/PandratorManager-0.9.34-windows-x86_64.exe) [![Download for Linux (.AppImage)](https://img.shields.io/badge/Download_for_Linux-.AppImage-168572?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.20.1/PandratorManager-0.9.34-x86_64.AppImage)

# Pandrator 0.20.1

**Projects open faster on a large library.** On a copy of a 7.7 GB library with a cold cache, a large audiobook project opened in 2.8 seconds instead of 4.1, and opening a project read a quarter less from disk.

- **Every page loads sooner.** The live event stream's starting point was found by scanning the whole job event index; it is now two direct lookups. The event snapshot every page loads first reads 17 MB instead of 40 and takes 0.3 seconds instead of 0.65.
- **The workflow view** takes 0.54 seconds instead of 0.97 on a large audiobook. Its check of where a correction came from follows the correction's own links instead of starting from every file in the project, and its progress count no longer reads every speech block.
- **The speech plan status** no longer builds a second copy of the workflow view to find the selected text, and measures the longest block in the database, about a fifth faster.
- **A translation project's summary** reads its language branches' translations in two queries instead of two per branch.
- **Updating.** No database changes: 0.20.0 can open the library again if you go back. MCP (0.9.6) and the Manager (0.9.34) are unchanged.

[Detailed changes](https://github.com/lukaszliniewicz/Pandrator/blob/v.0.20.1/docs/release-changes-0.20.1.md).

Includes **Pandrator 0.20.1**, **MCP 0.9.6**, and **Manager 0.9.34**. Use the Windows or Linux Manager download to install or update; the Windows launcher is unsigned. `SHA256SUMS` covers release assets. GitHub's source archives are intended for developers.
