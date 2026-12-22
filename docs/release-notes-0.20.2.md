[![Download for Windows (.exe)](https://img.shields.io/badge/Download_for_Windows-.exe-2563eb?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.20.2/PandratorManager-0.9.34-windows-x86_64.exe) [![Download for Linux (.AppImage)](https://img.shields.io/badge/Download_for_Linux-.AppImage-168572?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.20.2/PandratorManager-0.9.34-x86_64.AppImage)

# Pandrator 0.20.2

**The speech plan loads faster in projects with a long history.** On a copy of a 7.7 GB library with a cold cache, the speech plan status of a voiceover with 137 plan revisions took 0.9 seconds instead of 2.4 and read 39 MB from disk instead of 113.

- **The plan's history** is totalled from a new index instead of from every stored revision with all its settings.
- **The status resolves only the speech settings**, the one section it uses, instead of every section of the project's settings.
- **Checking whether a project is busy** no longer opens its past jobs and generation runs.
- **Updating.** The first start copies the databases to `backups/pre-web-<date and time>` in the data folder, then adds three indexes, which took 9 seconds on that library, and checks the database. The copy and the check take several minutes on a large library. Pandrator 0.20.1 cannot open the upgraded database; to go back, restore that copy, which does not hold anything made in 0.20.2. It also brings back any API token, link or access you have withdrawn since, so withdraw those again before others can reach the server. MCP (0.9.6) and the Manager (0.9.34) are unchanged.

[Detailed changes](https://github.com/lukaszliniewicz/Pandrator/blob/v.0.20.2/docs/release-changes-0.20.2.md).

Includes **Pandrator 0.20.2**, **MCP 0.9.6**, and **Manager 0.9.34**. Use the Windows or Linux Manager download to install or update; the Windows launcher is unsigned. `SHA256SUMS` covers release assets. GitHub's source archives are intended for developers.
