# Pandrator 0.20.6 changes

Changes since [0.20.5](release-notes-0.20.5.md).

## Updating

- **There is no database change after 0.20.2**, so 0.20.2 to 0.20.5 can open the data folder again. Coming from 0.20.1 or earlier, the first start runs the upgrade described in the [0.20.2 changes](release-changes-0.20.2.md).
- **The Manager is new (0.9.35)**, and so is MCP (0.9.7). An older Manager can run Pandrator 0.20.6, but restarts slow services as before.

## Saving on a busy disk

- **The lock.** A save releases the database before it waits for the disk. In a test with three writers on a busy disk, the longest time the database was locked fell from 11.5 to 2 seconds.
- **Power cuts.** A save is reported as done only when it is on disk, as before, with one exception. If the disk reports an error, Pandrator stores the changes a second way. If that fails too, the save that met the error is still reported as done, but may be lost in a power cut. Pandrator logs this and refuses further changes with an error.
- **Waiting.** A job waits up to two minutes for the database, most requests 30 seconds. Opening a page or reading a job no longer waits for it.
- **A job that gives up** ends with `database_busy` and says so in plain words. A narration run is no longer left "running" after its job has ended.
- **Free space** is measured again after a wait, before a job reserves it.
- **For API clients.** A change that could not be saved gets 503 `database_busy` with `Retry-After`. The MCP passes this on with advice on trying again.
- **Logs.** Each line in the server's and the worker's logs has a time.

## Adding languages

- The words and captions of the transcript are copied inside the database. For five languages of a long recording, 7,113 statements became 1,161 and 182 seconds of lock became 21, on a machine about equally busy.
- New captions and words get IDs in the order of time. Existing IDs stay valid.

## The Manager

- **Slow to answer.** A service that runs but does not answer in time is restarted after two minutes without an answer. One that has stopped, refuses connections or gives wrong answers is restarted as quickly as before.
- **Opening Pandrator** from the tray or the command line works while the server is slow.
- **Automatic restarts** are shown for a week on the service's card, in the Manager's API and through MCP.

## Segment narration

- **Generate audio** reuses the prepared text while its source and the settings that decided its blocks are the same, and segments the book again when one of them has changed or it cannot tell. Another voice, or another speech service with the same block length, is not a change. If something did change, Pandrator names the setting.
- **A speech plan you have worked on** keeps its blocks when only the block length changes, and Pandrator says so. This covers edits, annotations, optimised text and sounds. Run Segment narration yourself if you want new blocks.
- **Two identical results.** If Segment narration ran twice on the same text, you can choose either result and keep the speech plan.
- **Texts prepared with an earlier version** are recognised too, when the settings of their speech plan can prove how they were made. A change of language made since then is not noticed for them.
- The window that asks before a new run counts the blocks that would be left without audio. On a long book the number can take up to two minutes to appear; you can start the run without waiting for it.
