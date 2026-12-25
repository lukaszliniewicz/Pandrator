# Pandrator 0.20.7 changes

Changes since [0.20.6](release-notes-0.20.6.md).

## Updating

- **There is no database change after 0.20.2**, so 0.20.2 to 0.20.6 can open the data folder again. Coming from 0.20.1 or earlier, the first start runs the upgrade described in the [0.20.2 changes](release-changes-0.20.2.md).
- **The Manager is new (0.9.36)**, and so is MCP (0.9.8). An older Manager can run Pandrator 0.20.7, but has the two Windows faults below. MCP 0.9.8 also works with Pandrator 0.20.6. If it asks that version for a new speaker turn within a split, it gets an error.

## Joining text

- **Captions, lines and split text** keep the space before a word that starts with an apostrophe, in every language. A closing quotation mark stays with its word.
- **Words from speech recognition** are still joined where they belong together, as in `it` + `'s`. This does not apply to Dutch, Afrikaans and Frisian, which write such words apart.
- **Cutting a recording** accepts captions written either way.

## Splits and speakers

- **A split keeps one turn.** A part starts a new turn if its speaker differs from the one before, or if its boundary is listed in the new field `new_turn_boundary_ids`.
- **A merge can start a turn** with `starts_new_turn`, in a correction by an assistant and in the built-in one.
- **Boundary IDs in the wrong form** use up one attempt of the built-in correction. They used to stop the job.

## Batches of an assistant

- **When a batch is handed in**, Pandrator lays it out as subtitles before it accepts it, about 12 ms per caption. A refusal has status 422, code `invalid_model_response`, and `details` with `reason` (`subtitle_text_changed` or `subtitle_timing_capacity`) and `cue_ids`. The refusal neither ends nor renews the lease: submit the corrected batch before the lease expires, or renew it.
- **If the finished text is refused**, the batches concerned become `ready`, the run goes back to `running`, and `error_message` names the captions. The other batches stay accepted. If a batch was corrected in the meantime, an older refusal does not touch it.
- **The answer to a submission** describes the batch that was submitted. It used to describe the last batch of the run.
- **Interjections.** The finished text is compared in the order of time, and also per speaker or per passage, because a long passage is split around what another person says meanwhile.
- See [Passive processing](guides/passive-dispatch.md).

## Listening to a caption again

- **The video's checksum** is taken from the project as long as the file's size and date have not changed.
- **FFmpeg** starts ten seconds before the caption. For a caption 25 minutes into a 917 MB video, cutting out the sound took 0.9 seconds instead of 36, and 25 MB were read instead of 782. In 13 audio and video formats the clip starts within a millisecond of where it did.
- What remains is the listening itself: a few seconds with a cloud service, and about 40 seconds with Whisper on the computer where I measured it.

## Windows

- **Word lists.** LiteLLM's Windows package has the lists for counting tokens with the wrong line ends. Pandrator puts them right before it loads LiteLLM. If it cannot write them, LiteLLM downloads them as before.
- **Uninstalling** could leave a folder named `.pandrator-manager-uninstall-…` with a copy of the Manager's program next to the `Pandrator` folder. The script that removes them never started.
- **RVC** did not start when the path to Pandrator contained a space, as in `C:\Users\Jan Kowalski`.
