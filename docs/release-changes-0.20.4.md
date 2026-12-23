# Pandrator 0.20.4 changes

Changes since [0.20.3](release-notes-0.20.3.md).

## Updating

- **There is no database change after 0.20.2**, so 0.20.2 and 0.20.3 can open the data folder again. Coming from 0.20.1 or earlier, the first start runs the upgrade described in the [0.20.2 changes](release-changes-0.20.2.md).
- **MCP (0.9.6) and the Manager (0.9.34) are unchanged.**

## Voices that need a reviewed transcript

- **Where it shows.** The speech settings and the voice library have a button to review the transcript. The Voice page, the cast and the dialog for a single block mark the voice.
- **For the model you chose.** All audio.cpp models share one link to a voice, and it used to show as ready whatever the model.
- **Drama 3 and CosyVoice3.** The catalogue called the transcript recommended for Drama 3, which refuses a recording without one, and required for CosyVoice3, which does not. Both are corrected.
- **VoxCPM2** needs the transcript only with ultimate cloning on. The voice lists do not know about that option, so it is still refused when a run starts, with a message that names the voice.
- **For API and MCP clients.** The voice catalogue has a new status, `needs_transcript`. A voice in that state does not count as ready.

## Voices saved with a project

- **What is replaced.** Only a copy that the chosen model refuses for want of a transcript, once the voice has a reviewed one. Every other saved copy stays as it is.
- **When.** When the cast or the narrator is saved, or when a run starts. A start keeps the new copy in the project if the person starting it may edit the project.
- **A voice saved with a single block** is part of the plan the run uses, so it is replaced when the block's voice is next saved.
- **Several starts queued together** on such a project: the first repairs the voice, and the others ask you to refresh. This happens once.
- **Finished narration** in a project with several voices is compared with the project's saved narrator, as a run does. It read "voice changed" straight after it was made.

## Preparing narration again

- **The warning** is in the window for running Segment narration again and in the choice to refresh the text before generating. The blocks are built from the source text, so edited blocks go back to it and need new audio. The old version, with its edits and audio, stays in history.
