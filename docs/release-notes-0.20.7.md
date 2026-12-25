[![Download for Windows (.exe)](https://img.shields.io/badge/Download_for_Windows-.exe-2563eb?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.20.7/PandratorManager-0.9.36-windows-x86_64.exe) [![Download for Linux (.AppImage)](https://img.shields.io/badge/Download_for_Linux-.AppImage-168572?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.20.7/PandratorManager-0.9.36-x86_64.AppImage)

# Pandrator 0.20.7

**Corrections and translations by an assistant come back right.** In a long recording, an assistant's work could lose spaces, invent speakers, or be refused after the last batch. Checking what was said meant waiting for minutes each time.

- **A space before an apostrophe stays.** Subtitles put together from several captions lost it in front of words such as `’t` in Dutch or `’n’` in *rock ’n’ roll*. A Dutch correction could not be finished because of this.
- **A caption split for its length keeps its speaker.** Each part used to count as a new person speaking. Now a part starts a new turn only if the assistant says so or names another speaker. Captions that were split earlier stay as they are, because their data does not show why they were split.
- **Text that does not fit is refused at once.** Each batch is checked when the assistant hands it in, and the answer names the captions to change. If the finished text is still refused, only the batch concerned opens again.
- **An interjection no longer blocks a correction.** When one person said something during a long passage of another, the finished text could be refused although nothing in it had changed.
- **Listening to a caption again starts in seconds.** Pandrator used to read the whole video twice for each request.
- **On Windows, language models start without an internet connection.** The library Pandrator uses for them came with damaged word lists and downloaded them again on first use. Without a connection, not even a model on the same computer worked.
- **Updating.** Download Manager 0.9.36 with the links above and run it over the old one, as the Manager does not update itself. On Windows it no longer leaves a folder of its own behind when you uninstall, and starts RVC when the path to Pandrator contains a space. As before, uninstalling keeps your projects and media unless you choose to delete them too. There is no database change after 0.20.2. Coming from 0.20.1 or earlier, the first start upgrades the database; read the [0.20.2 release notes](https://github.com/lukaszliniewicz/Pandrator/releases/tag/v.0.20.2) first.

[Detailed changes](https://github.com/lukaszliniewicz/Pandrator/blob/v.0.20.7/docs/release-changes-0.20.7.md).

Includes **Pandrator 0.20.7**, **MCP 0.9.8**, and **Manager 0.9.36**. Use the Windows or Linux Manager download to install or update; the Windows launcher is unsigned. `SHA256SUMS` covers release assets. GitHub's source archives are intended for developers.
