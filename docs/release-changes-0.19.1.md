# Pandrator 0.19.1 changes

Changes since [0.19.0](release-notes-0.19.0.md). An interrupted timing repair can be continued, and smaller faults found while reviewing 0.19.0 are fixed.

## Updating

- **No database changes.** Pandrator 0.19.0 can open the library again if you go back.
- **The Manager is unchanged** (0.9.34). **MCP 0.9.5** describes how a timing repair continues.

## Timing repair

- **An interrupted pass can be continued.** A timing repair pass that accepted one or more repairs and then stopped (a pause, a restart of its worker, a lost lease) left the voiceover's plan on the repaired block. A new request on the voiceover was refused because a repaired block held the plan, and a request on that block was refused because it was itself a repair, so the blocks after the stop were never checked (#990). A request on either now continues the same pass: the same voiceover and block list, the thresholds the pass began with, from the block after the last one it tried. Repairs already accepted are kept and not tried again; a block they split is walked past, not repaired twice. A block whose attempt was cut off before its decision is tried again.
- **The history offers the continuation.** The split / repair history shows **Continue timing repair** when a pass can be continued, and stops offering it once the continuation runs. Through the API and MCP, asking for a timing repair on the voiceover or on its repaired block gives the same job.
- **A paused voiceover is resumed first.** A continuation request on a paused voiceover asks for it to be resumed, and resuming continues an automatic pass by itself. While the automatic pass is still running, a request is refused instead of queueing a second repair behind it. A cancelled or failed voiceover is not offered a continuation.
- **Pause and cancel work on the repaired block.** During a continuation, pausing or cancelling from the repaired block the plan shows stops the continuation. Cancelling leaves that block, which holds the current audio, as it was.
- **A lost worker during the automatic pass** no longer marks the finished voiceover as failed: its audio was complete before the pass began. The pass's own state is recorded with the job, so it can be continued.

## Audiobooks

- **A copied take keeps its sound events protected.** Trailing breath removal leaves a block alone when its speech has authored sound events. A take copied from another project lost its link to the run that made it, so its events were not seen and its breath could be removed; its copied provenance is now read, and checked, the way voice recasting reads it.
- **A short source file names what failed.** "Source PCM ended before its declared frame bounds" now names the block, the take and the file.

## Connections

- **A refused save leaves the keyring as it was.** Saving speech or speech recognition connections wrote each key to the system keyring as it reached that connection. When a later connection made the save invalid, the database rolled back but the keyring kept the new key, and a connection sharing that keyring entry then used it. Every connection is now checked first, including its storage choice and whether the environment variable or secret file it names can be read, and keys are written only when the whole save is valid.

## Exports and the Output page

- **An export that names no run is bound to its assembly.** An export sent from the Output page fixes its media when it is scheduled but chooses its speech when it runs. If the plan was changed and reassembled while it waited, it mixed the new speech with the old plan. It is now refused, as an export planned through the workflow planner already was.
- **Removable outputs keep their row.** The Output page loaded every page of assembled audio but only the first 300 outputs of other kinds, so an older audiobook or dubbing output could lose its remove button. Both now load in full.
- **The cast panel keeps a comparison running.** A voice comparison that became due again for the same voices cancelled the one in flight and started over.

## Subtitle evidence

- **MAI-Transcribe 2 evidence uses the MAI-Transcribe 1.5 connection again.** In a workspace with only MAI-Transcribe 1.5 connected, MAI-Transcribe 2 evidence reuses that connection with the verbatim style. Since 0.9 its settings were adjusted outside the part that reaches the connection, so both were lost.

## Manager

- **The Doctor stops when the Manager shuts down.** A Doctor check running at shutdown kept the Manager waiting until it finished; it now finishes the database checks and starts nothing after them. This reaches the Manager with its next release.

## Development

- **`PANDRATOR_E2E_PORT`** moves the browser tests' server and the address the tests open together; the default stays 8098.
- A browser test that opened the voice workflow's **Renderers** section now opens it until it stays open; a lost click failed it on Windows Firefox.
