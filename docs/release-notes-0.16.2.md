[![Download for Windows (.exe)](https://img.shields.io/badge/Download_for_Windows-.exe-2563eb?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.16.2/PandratorManager-0.9.34-windows-x86_64.exe) [![Download for Linux (.AppImage)](https://img.shields.io/badge/Download_for_Linux-.AppImage-168572?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.16.2/PandratorManager-0.9.34-x86_64.AppImage)

# Pandrator 0.16.2

**Local speech works again on most Linux systems: Manager 0.9.34 moves to audio.cpp 0.9.7, which needs a much older C library than 0.9.6, and checks the system before it installs anything. It also brings new voices in fifteen languages.**

- **Download Manager 0.9.34.** The Manager does not update itself: download it with the links above and run it over the old one. It updates Pandrator to 0.16.2 and audio.cpp to 0.9.7 and keeps your speech models; if it cannot verify one, it asks before downloading it again.
- **Linux.** audio.cpp 0.9.6, shipped with 0.16.1, needs glibc 2.43, so local speech could not run on Ubuntu 24.04, Debian 13 or Fedora 39 to 43. 0.9.7 needs glibc 2.38, and its CUDA build 2.35, which Ubuntu 22.04 and Debian 12 have too. The Manager now checks the system's glibc before it downloads anything and says which version is needed.
- **New voices.** kale-tts-1 Nano and Tiny (ten English voices, two of them British), KittenTTS 2 Mini (fifteen languages, 113 voices) and PocketTTS Greek.
- **Manager fixes.** `pandrator-manager update --component` keeps the component's settings instead of failing, and an update that would download installed speech models again lists them with their size and asks first.
- **Workflow plans** that would generate speech and then export are refused before anything runs: the new takes could never reach that export.

[Detailed changes](https://github.com/lukaszliniewicz/Pandrator/blob/v.0.16.2/docs/release-changes-0.16.2.md).

Includes **Pandrator 0.16.2**, **MCP 0.9.1**, and **Manager 0.9.34**. Use the Windows or Linux Manager download to install or update; the Windows launcher is unsigned. `SHA256SUMS` covers release assets. GitHub's source archives are intended for developers.
