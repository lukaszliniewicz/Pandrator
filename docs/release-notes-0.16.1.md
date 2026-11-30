[![Download for Windows (.exe)](https://img.shields.io/badge/Download_for_Windows-.exe-2563eb?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.16.1/PandratorManager-0.9.33-windows-x86_64.exe) [![Download for Linux (.AppImage)](https://img.shields.io/badge/Download_for_Linux-.AppImage-168572?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.16.1/PandratorManager-0.9.33-x86_64.AppImage)

# Pandrator 0.16.1

**Manager 0.9.33 brings audio.cpp 0.9.6 and seven new speech models, and MioTTS and VibeVoice speak for the first time. Every offered speech model now names its licence, and each family's voice and transcript rules were checked against audio.cpp's own specifications.**

- **Download Manager 0.9.33.** The Manager does not update itself: download it with the links above and run it over the old one. It updates Pandrator to 0.16.1 and audio.cpp to 0.9.6, and downloads no speech model again. Coming from 0.15? The first start upgrades the library's database one way, as the [0.16.0 notes](https://github.com/lukaszliniewicz/Pandrator/releases/tag/v.0.16.0) explain.
- **New speech models.** ZONOS3-Mini and ZONOS2 clone a voice in nine languages. VoxMel (English and Mandarin) and M5-TTS VoiceClone clone from a recording and its exact transcript. PocketTTS Small, tiny-voca (20 MB, English) and LFM3-Audio (18 languages, built-in voices) complete the set.
- **Models that could not speak now can.** MioTTS gets the MioCodec decoder it always needed, installed with it (299 MB). VibeVoice failed on every request since it was added; it now clones one voice from a reference recording. MagpieTTS speaks on 0.9.6, Fish Audio S2 Pro asks for the transcript it needs before it clones, and six models that refuse a transcript no longer receive one.
- **Licences and capabilities.** 31 more speech families name the licence on their weights, so the commercial-use filter covers them. A review of every family against its specification corrected which models need a transcript and removed tuning controls that appeared twice or could not work.
- **Fixes.** A hung FFmpeg or FFprobe costs one task, not the whole job (#177). On Windows, Pandrator warns when the data folder is too long for Windows paths and names it when a job fails (#172, #176). The Output page names the audio version an export will use (#179). With a custom speech endpoint, the page of blocks loads four to five times faster. The Manager stops promptly while its Doctor checks a large database.

Thanks to Patrick Nadeau (@ValtorX), who contributed the media time limits (#177), the Windows path warnings (#176) and the export audio version (#179).

[Detailed changes](https://github.com/lukaszliniewicz/Pandrator/blob/v.0.16.1/docs/release-changes-0.16.1.md).

Includes **Pandrator 0.16.1**, **MCP 0.9.1**, and **Manager 0.9.33**. Use the Windows or Linux Manager download to install or update; the Windows launcher is unsigned. `SHA256SUMS` covers release assets. GitHub's source archives are intended for developers.
