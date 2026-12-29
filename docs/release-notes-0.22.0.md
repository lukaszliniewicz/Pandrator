[![Download for Windows (.exe)](https://img.shields.io/badge/Download_for_Windows-.exe-2563eb?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.22.0/PandratorManager-0.9.42-windows-x86_64.exe) [![Download for Linux (.AppImage)](https://img.shields.io/badge/Download_for_Linux-.AppImage-168572?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.22.0/PandratorManager-0.9.42-x86_64.AppImage)

# Pandrator 0.22.0

**Installing leads you to a first spoken sentence, opening Pandrator is one click in the menu, and when something goes wrong you are told what and what to do.**

- **Your first voice.** The Manager asks what you want to do, chooses a model that suits the computer, shows the real download size and ends with a sentence spoken by the new voice. In Pandrator, a new installation asks who should read before it asks for a text.
- **Easier to open.** Pandrator is in the Start menu or the application menu, and on Windows under **Installed apps**. It opens at once after a restart, also while a speech engine is still loading. You decide whether it starts when you log in: a new installation does not.
- **Plain words when something fails.** Jobs say what was wrong: a file, a service that is not running, a key, a limit. A refusal ends a run at once, a limit is waited out as the provider asks, and a short fault in the network no longer ends it.
- **Nothing you typed is lost.** If Pandrator stops answering, the page says so, keeps your text and connects again by itself. A page left open over an update asks to be loaded again.
- **Speech servers of your own.** Pandrator shows what it found at the address and lets you hear a sentence before you save. Addresses behind a path, a proxy or a key work.
- **Updating.** If an update cannot upgrade your library, the previous version comes back. The two newest copies of the library are kept, and free space is checked first.
- **Assistants.** Ready-made settings for Claude Desktop, Cursor and VS Code; connecting to a Pandrator on another computer works without a browser.
- **Audiobooks** are exported as M4B with chapters and a cover unless you choose otherwise.
- **Video on Windows.** Burned-in subtitles and video books work in every installation. Before, one made by the Manager lacked a part for them and ended with an error.
- **Smaller and tidier.** A new installation needs several hundred megabytes less. **XTTS training is gone; models trained elsewhere can still be uploaded.** The old command line installer is gone too, and the Manager takes over its installations.

[Detailed changes](https://github.com/lukaszliniewicz/Pandrator/blob/v.0.22.0/docs/release-changes-0.22.0.md) · [Installation guide](https://github.com/lukaszliniewicz/Pandrator/blob/v.0.22.0/docs/getting-started/installation.md)

**Updating.** Open the Manager's **Maintenance** page and use **Review update**, first for the Manager and then for Pandrator. If your Manager is 0.9.39, or older than 0.9.15, download Manager 0.9.42 with the links above and run it over the old one. The database does not change if you come from 0.21. **If you use XTTS v2, update it too: the installed one can be reached from other computers in your network, the new one only from yours.** If you made sound effects with the older model, the current one is downloaded once (1.7 GB) when you next make a sound.

Includes **Pandrator 0.22.0**, **MCP 0.9.13**, and **Manager 0.9.42**. Use the Windows or Linux Manager download to install or update; the Windows launcher is unsigned. `SHA256SUMS` covers release assets. GitHub's source archives are intended for developers.
