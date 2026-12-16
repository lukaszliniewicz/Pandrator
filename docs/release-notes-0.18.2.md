[![Download for Windows (.exe)](https://img.shields.io/badge/Download_for_Windows-.exe-2563eb?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.18.2/PandratorManager-0.9.34-windows-x86_64.exe) [![Download for Linux (.AppImage)](https://img.shields.io/badge/Download_for_Linux-.AppImage-168572?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.18.2/PandratorManager-0.9.34-x86_64.AppImage)

# Pandrator 0.18.2

**Only a sign-in or token that may manage credentials can now set where Pandrator connects, which credential it reads, or which programs and files it runs on its own machine.**

- **Update if you gave anyone an API token** with `app.write` or `app.run`, MCP tokens included. Such a token could set connection, endpoint, credential-reference and executable settings that only `app.credentials.write` should allow, either in a project's settings or inline with a run.
- **What such a token still does.** It selects existing connections, providers, models and voices, edits everything else and starts runs. Settings you stored keep working, and nothing changes for your own sign-in or for tokens with `app.credentials.write`.
- **Executables and file paths** (the audio.cpp, CrispASR and Qwen aligner programs, their model and cache paths, ffmpeg, ffprobe, the book font) are taken only from the original workspace's settings. In collaboration mode, a value another workspace stored makes runs there ask for it to be cleared, after which they use the installed defaults; a project holding one cannot be copied until it is cleared.
- **The security log** now writes each event at once when Pandrator runs as a service.
- **Updating.** No database changes; 0.18.1 can open the library again if you go back. The Manager and MCP are unchanged.

[Detailed changes](https://github.com/lukaszliniewicz/Pandrator/blob/v.0.18.2/docs/release-changes-0.18.2.md).

Includes **Pandrator 0.18.2**, **MCP 0.9.3**, and **Manager 0.9.34**. Use the Windows or Linux Manager download to install or update; the Windows launcher is unsigned. `SHA256SUMS` covers release assets. GitHub's source archives are intended for developers.
