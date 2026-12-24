# Pandrator 0.20.5 changes

Changes since [0.20.4](release-notes-0.20.4.md).

## Updating

- **There is no database change after 0.20.2**, so 0.20.2 to 0.20.4 can open the data folder again. Coming from 0.20.1 or earlier, the first start runs the upgrade described in the [0.20.2 changes](release-changes-0.20.2.md).
- **MCP (0.9.6) and the Manager (0.9.34) are unchanged.**

## Preparing narration again

- **What is kept.** A block keeps its hand-edited text and its reviewed spoken form for as long as the source has the text the block was prepared from. If nothing else about the block changed, its audio stays too.
- **When the source wins.** When the source text of the block changes, or the source brings its own spoken form or speech markup for it.
- **When the source takes an edit over.** Once the source says the same as your edit, the block counts as unedited, and later changes of the source are followed.
- **Pauses set by hand** go back to the prepared ones. The block keeps its audio when its words, voice and settings are the same.
- **Copied projects** do not have the edit history. Text edited before the copy goes back to the source text when the copy is prepared again.
- **The warnings** in the window for running Segment narration again, and in the choice to refresh the text before generating, say this now. The first one no longer says that blocks with a hand-set pause need new audio, which was wrong.

## Running a stage twice

- **What is refused.** A second run of a stage that has a queued, running or cancelling job in the same project, from the web app, the API or the command line. Generate audio also counts as running while audio is generated from the review page, resumed or repaired.
- **What is not.** Exports, and stages started by a plan that an agent executes.
- **Translations.** Two translations of one project into different languages can no longer be queued together. A translation project, which keeps each language separately, is not affected.
- **For API clients.** The answer is 409 `stage_already_running`, with the job's ID. The command line prints the message and exits with 2.

## Subtitle files

- **SRT exports** leave out captions without text, also when only a speaker label is there, and number the ones they write.
- **Importing.** A subtitle file with a caption that has no text was already refused, and now also when the caption is only a repeated speaker label. A file with invalid captions gets the same answer, 422 `validation_error`, whichever way it was uploaded.
