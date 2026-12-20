[![Download for Windows (.exe)](https://img.shields.io/badge/Download_for_Windows-.exe-2563eb?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.19.1/PandratorManager-0.9.34-windows-x86_64.exe) [![Download for Linux (.AppImage)](https://img.shields.io/badge/Download_for_Linux-.AppImage-168572?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.19.1/PandratorManager-0.9.34-x86_64.AppImage)

# Pandrator 0.19.1

**A timing repair that stopped part way can be continued from where it stopped, and a set of smaller faults in audiobook assembly, connections, exports and the Output page is fixed.**

- **Timing repair.** A repair pass that accepted some repairs and then stopped, because it was paused, its worker was restarted or the computer went to sleep, could not be picked up again: the voiceover refused a new request and so did the repaired block, and the rest of the voiceover was never checked. Asking for a timing repair again now continues the same pass, with the thresholds it began with, from the block after the last one it tried. The split / repair history offers **Continue timing repair** when a pass can be continued. A worker lost during the automatic pass no longer marks the finished voiceover as failed.
- **Audiobooks.** A take copied from another project keeps its sound events protected from trailing breath removal. When a source file is shorter than expected, the assembly error names the block, the take and the file.
- **Connections.** Saving speech connections checks every connection before it writes any key to the system keyring, so a save refused for a later connection leaves the keyring as it was.
- **Exports.** An export sent from the Output page without a chosen run is refused if the assembly it was planned with was replaced while it waited, instead of mixing the new speech with the old plan.
- **Output page.** Audiobook and dubbing outputs beyond the first 300 keep their remove button.
- **Subtitle evidence.** MAI-Transcribe 2 evidence in a workspace with only MAI-Transcribe 1.5 connected uses that connection and the verbatim style again.
- **MCP 0.9.5** describes how a timing repair continues.
- **Updating.** No database changes, so 0.19.0 can open the library again if you go back. The Manager is unchanged.

[Detailed changes](https://github.com/lukaszliniewicz/Pandrator/blob/v.0.19.1/docs/release-changes-0.19.1.md).

Includes **Pandrator 0.19.1**, **MCP 0.9.5**, and **Manager 0.9.34**. Use the Windows or Linux Manager download to install or update; the Windows launcher is unsigned. `SHA256SUMS` covers release assets. GitHub's source archives are intended for developers.
