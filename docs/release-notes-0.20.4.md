[![Download for Windows (.exe)](https://img.shields.io/badge/Download_for_Windows-.exe-2563eb?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.20.4/PandratorManager-0.9.34-windows-x86_64.exe) [![Download for Linux (.AppImage)](https://img.shields.io/badge/Download_for_Linux-.AppImage-168572?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.20.4/PandratorManager-0.9.34-x86_64.AppImage)

# Pandrator 0.20.4

**Voices that lack a transcript no longer spoil a run.** Breeze, F5-TTS, Drama 3, Fish Audio S2 and several other local models refuse a cloned voice until its transcript is reviewed. Pandrator now says so when you choose the voice, and repairs projects that kept an old copy of one.

- **You are told before you start.** The speech settings, the Voice page, the cast and the voice library show when a voice still needs a reviewed transcript for the model you chose. The same voice can be ready for Qwen and refused by Breeze. VoxCPM2 is the exception: it needs the transcript only with ultimate cloning on, and you still find out when the run starts.
- **Projects with such a voice recover.** A project keeps its own copy of a cast or narrator voice. A copy made before the transcript was reviewed stayed for good, and every line with it failed ten times. Once you review the transcript, the next save of the cast or the next run replaces it. Without a transcript, the line is refused once, with a message that names the voice.
- **Finished narration stays finished.** In a project with several voices and a saved narrator, narration could read "voice changed" straight after it was made, and be made again.
- **Preparing narration again says what it leaves behind.** Corrections to blocks, reviewed spoken forms and manual pauses stay in the old version. Pandrator now says so before you confirm.
- **Updating.** There is no database change after 0.20.2. Coming from 0.20.1 or earlier, the first start upgrades the database; read the [0.20.2 release notes](https://github.com/lukaszliniewicz/Pandrator/releases/tag/v.0.20.2) first. MCP (0.9.6) and the Manager (0.9.34) are unchanged.

Thanks to Patrick Nadeau (@ValtorX), who tracked down the saved voices, fixed them and wrote the tests.

[Detailed changes](https://github.com/lukaszliniewicz/Pandrator/blob/v.0.20.4/docs/release-changes-0.20.4.md).

Includes **Pandrator 0.20.4**, **MCP 0.9.6**, and **Manager 0.9.34**. Use the Windows or Linux Manager download to install or update; the Windows launcher is unsigned. `SHA256SUMS` covers release assets. GitHub's source archives are intended for developers.
