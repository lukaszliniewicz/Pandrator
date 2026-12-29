[![Download for Windows (.exe)](https://img.shields.io/badge/Download_for_Windows-.exe-2563eb?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.22.3/PandratorManager-0.9.43-windows-x86_64.exe) [![Download for Linux (.AppImage)](https://img.shields.io/badge/Download_for_Linux-.AppImage-168572?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.22.3/PandratorManager-0.9.43-x86_64.AppImage)

# Pandrator 0.22.3

**The recordings you chose are the ones you get: in the export, in voice conversion and in the automatic workflow. People you share a project with can now make recordings too.**

- **Exports** contain the recording you chose for each passage, whichever run made it.
- **Voice conversion (RVC)** converts what you chose and stops when its service is not running. Before, a book could keep its old voice and count as converted.
- **XTTS settings** now take effect, wherever you set them.
- **Sounds and music.** Loud music no longer distorts loud speech, long music ends with the recording, and the panel says why a sound is missing.
- **Large files.** An interrupted upload goes on where it stopped, it can be stopped, and XTTS models can be uploaded in the browser.
- **Project links.** A guest can take a project from the upload to the finished audiobook, with the voices you chose.
- **Copies in a shared workspace** work for projects whose recording was attached or changed.
- **Where your text goes.** A plan names every service that will get it, and asks before anything goes to one outside your own network.

[Detailed changes](https://github.com/lukaszliniewicz/Pandrator/blob/v.0.22.3/docs/release-changes-0.22.3.md) · [Installation guide](https://github.com/lukaszliniewicz/Pandrator/blob/v.0.22.3/docs/getting-started/installation.md)

**Updating.** Open the Manager's **Maintenance** page and use **Review update**, first for the Manager and then for Pandrator. If your Manager is 0.9.39, or older than 0.9.15, download Manager 0.9.43 with the links above and run it over the old one. The database does not change if you come from 0.21 or 0.22. **XTTS settings you changed earlier now take effect**, so check them. **In an installation with several accounts**, an administrator has to allow the address of a model or speech server in your own network before others can use it.

Includes **Pandrator 0.22.3**, **MCP 0.9.16**, and **Manager 0.9.43** (unchanged). Use the Windows or Linux Manager download to install or update; the Windows launcher is unsigned. `SHA256SUMS` covers release assets. GitHub's source archives are intended for developers.
