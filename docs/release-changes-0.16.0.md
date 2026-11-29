# Pandrator 0.16.0 changes

Changes since [0.15.1](release-notes-0.15.1.md). The data model under the speech plan is reworked so that nothing is copied that can be shared: a revision lists the blocks it keeps, a run lists the takes it keeps, and a speaker plan is stored as one row per block. This answers Patrick Nadeau's reports [#158](https://github.com/lukaszliniewicz/Pandrator/issues/158) and [#178](https://github.com/lukaszliniewicz/Pandrator/issues/178) and the remaining cases of [#169](https://github.com/lukaszliniewicz/Pandrator/issues/169).

## Upgrading

- **The upgrade is one way.** Migrations 0090 to 0094 split the block table into block content and revision lists, give each block a hash of its own content, store speaker plans as rows and let runs list the takes they keep. A 0.15 release cannot open the upgraded database. Keep the backup until you are sure you will stay on 0.16.
- **A backup first, every time.** Before the upgrade the databases and settings are copied to `backups/pre-web-<date and time>` in the data folder with SQLite's own backup, which includes commits still waiting in the write-ahead log. Earlier releases took a plain file copy, which could miss them. A file SQLite cannot read is still copied byte for byte, with a warning.
- **All or nothing.** The upgrade runs in one transaction. If it is stopped, or the machine loses power, the database is left as it was, and the next start begins again from the start, with a new backup. A test kills the upgrade in three of its steps and checks that the next run gives the same data.
- **Pandrator answers while it upgrades.** The server binds its port at once and serves a progress page while a background thread upgrades the database and builds the app. The page names the step (backing up, upgrading, step 3 of 5, starting), shows how long it has run, and opens the app by itself when it is ready. A tab of the app left open moves to the page and back. Manager 0.9.32 finds the server healthy within seconds, so it no longer takes a long upgrade for a hung start, and **Open** shows the page and lands in the app signed in. If the upgrade fails, the page stays up with the reason and, on the computer itself, where the log and the backup are; a restart would only run into the same failure.
- **For scripts and agents.** `GET /api/v1/health` answers 200 with `"ready": false` and a `startup` object (phase, step, step count, elapsed time) while the server prepares, and `"ready": true` from the app. Every other API route answers 503 with the code `starting` and `Retry-After` until then. A worker started meanwhile waits for the server instead of running the same upgrade.
- **The migration's progress reaches the service log**, step by step, with the progress lines of the longest steps. The check of every reference that ends the upgrade reads the whole database, and the page and the log now say so instead of showing the last step for minutes.
- **A database without its migration marker is kept.** Start-up used to decide between "upgrade" and "import from the old application" from `migration-web-v1.json` alone, and renamed a database without it to `pandrator.sqlite3.incomplete-<id>`, starting empty. That is what happened to a database restored on its own, since the backups do not include the marker. A readable database with a schema version is now kept and the marker written again.
- **A second process waits for the lock.** The migration connection waits up to fifteen minutes for the write lock instead of five seconds.

On a 5,000-block cast book (80,012 plan blocks, 287 MB) the upgrade took 30 s. A real 5.7 GB library (173 projects, 673,893 listed blocks, 442,157 takes) was ready after 14 minutes on a busy machine, the backup and the final reference check included; its four slow steps take under seven minutes on a quiet one. Every block of every project read back as 0.15 read it, block by block.

## Speech plans

- **Revisions share their blocks.** A new revision lists the blocks it keeps instead of copying them, so an edit, split or merge on a long book writes what changed, not the whole plan. Blocks you did not edit keep their IDs, through splits and merges too.
- **A successor instead of a new revision.** The first content edit of a block an older revision also lists gives the block a successor under a new ID in the same revision (`previous_segment_id` names the old one; MCP warns with `speech_plan_segment_replaced`). An edit of a reviewed or used revision still copies the plan into a new revision (`speech_plan_revision_forked`), which now lists the untouched blocks. The web client keeps the view, the selection and the filter when an edited block returns under a new ID in the same revision.
- **History shows the current take.** A block several revisions share has one take selection, so an older revision shows the block's current take. Its own runs still name the takes they made.
- **Pages read only what they show.** A page of blocks, the speech inspector and the segment preview read and freeze only the blocks they display, and a page asks for the speech service catalogue's key once per request instead of dozens of times a block. Reading every block of all 173 projects of that real library took 175 s, against 347 s with 0.15.

## Preparing a plan again

- **What did not change is kept.** **Prepare speech plan** and **Segment narration** store the plan again as an edit would: every block whose content did not change is kept with its recordings, voices, marks and speaker plan entry, and version history names the revision "Prepare speech plan again". Segment narration kept nothing before. The prepare receipt counts every kept block with audio as reused; whether that audio still matches the current settings is the start preview's answer, as for any block.
- **Audio follows a block written again.** A block written in place of exactly one earlier block, with the same words and another pause, paragraph flag, markup or cue window, is offered that block's take, which it gets when the take is a completed recording of the same words made with the identity the block would be rendered with now. Other new blocks can still inherit by provenance. The subtitle workflow's own store does the same, so a moved cue keeps its audio on either route, and Segment narration's result now reports `audio_reuse`.
- **The text pipeline keeps its work.** NeMo normalisation and sentence segmentation, nearly all of a long book's preparation time, keep their answers per piece of text in `cache/text-pipeline.sqlite3` in the data folder, shared by every project and keyed by the text, language, options and exact library and model versions. A 13,103-block book: 23.7 minutes the first time, 3.8 s prepared again unchanged, 17.5 s after a hundredth of its paragraphs changed, with the same blocks byte for byte. The file is disposable and its oldest entries go past about 450 MB.
- **A long book's first preparation is shorter.** The pieces the cache does not hold are normalised by NeMo in up to four worker processes (about 300 MB of memory each) that end with the preparation: 21.8 to 13.6 minutes on the same book. NeMo is not installed on Windows, so nothing changes there.
- **A failed model is tried again.** A sentence segmenter or NeMo load that failed is retried after a minute instead of never, so one transient failure no longer cuts every later book with the rule-based fallback until a restart. NeMo is asked once per text, so a text is never part normalised.

## Speaker plans

- **Stored as rows.** A speaker plan's units and annotations are entries, one per block, instead of two documents per plan.
- **Carried with the blocks.** A split, merge, batch edit, repair split, re-segmentation draft, restore or preparation carries the adopted plan block by block: an unchanged block keeps its entry, a block made from others takes its entry from the slice or join of its parents' reviewed markup, and only the rest is sent to review. Before, all of these except an unchanged restore left the new revision without the plan.
- **An edit that fits keeps the plan current.** When every block an edit changed still fits, the plan takes their new text and is stamped again, so the speech inspector, adoption and analysis keep working; before, any content edit locked the inspector until the plan was copied and reviewed again, and that copy dropped the entries around the edit. An edit to a plan that earlier edits left stale judges the whole revision and heals it once every block fits.
- **One refusal, and an acknowledgement that names its plan.** Every path that synthesises from a revision (generation start, workflow audio stage and its preflight, recast, and the staged revisions of voiceover repair and regroup) refuses a revision that lost the plan its lineage adopted, in one place. "Generate without the speaker plan" is stored on the revision with the plan it went without, kept for revisions edited or prepared again from it while some of its text survives, and holds only while that plan is the one missing: a later plan lost by an edit is asked about again.
- **A pSSML plan freezes the project's characters.** A pSSML delivery plan, the default kind, stores no character dictionary, and a book whose blocks carry speaker markup then failed on the page of blocks ("unresolved speaker reference") and at every start. Such a plan now freezes the project's current characters; a plan with a dictionary of its own uses it as before.

## Runs and audio

- **A run lists the takes it keeps.** A start of the missing or stale blocks lists the takes of the blocks it keeps instead of copying each into the new run ([#158](https://github.com/lukaszliniewicz/Pandrator/issues/158)). A block's take list stops growing with every such run, and its selected take stays the one it was, naming the run that made it.
- **Deleting a run keeps shared audio.** Takes a later speech plan or another run uses stay, without a run; deleting such a run no longer changes the selected take of blocks it did not render. The confirmation says so.
- **Every block keeps its pause when a run renders some.** Since 0.15.0 a run of some blocks (missing or stale audio) was assembled with the pauses of the rendered blocks only, and a voice-change gap could be lost, silently. The run now freezes every block's pause from the whole book. **Assemble such a run again** to correct an assembly made with 0.15.
- **A regenerate written into another completes** ([#178](https://github.com/lukaszliniewicz/Pandrator/issues/178)). A regenerate that wrote into a standalone regenerate left both runs `partial`. The writer now answers as the run it wrote into in the resolver, the coverage, finalisation and assembly. A writer 0.15 left `partial` stays so: assemble the run it wrote into, or assemble with no run named.
- **Timing repair and comparison exports read a run as assembly does.** Naming a regenerate that wrote into the full run finds every block, and a block a standalone regenerate keeps after an edit exports with the run that made its take.
- **A voice reference changed after a run was queued** fails the run only when it changes a block the run renders; kept blocks it touches are then shown as needing new audio.
- **One block's compile failure stays with that block.** A block whose delivery failed to compile (for example a Vertex block over 8,000 bytes) marked every later block of the start unavailable, with the first block's error. Only a failed freeze of the whole plan marks the revision now.
- **Starts and runs do less per block.** A start reads each block once, builds the context windows once, binds the narrator once, judges a stale-only start's kept takes once and stores only the rendered blocks' share of the snapshot (4.7 MB instead of 12 MB for a start of some blocks of a 5,000-block book). A run checks only the blocks it renders, and its work per block no longer grows with the book.

Measured on a 5,000-block cast book with a speaker plan and performance on, five blocks to render:

| Start | 0.15 code | 0.16.0 |
| --- | ---: | ---: |
| missing blocks | 11.5 s | 2.1 s |
| stale blocks | 20.8 s | 7.3 s |
| every block, context mode on | about 100 s | 6.3 s |
| stored per start of some blocks | 12 MB | 4.7 MB |

A book without a speaker plan, cast or block voices starts in 1.3 to 1.5 s at 5,000 blocks. A run's work per rendered block fell from about 260 ms to 117 ms, and a cast job's from 1.15 s to 0.41 s.

## Document optimisation

- Document optimisation is one workflow stage, `optimize_tts`, instead of two definitions under two names. Requests that name `optimize_document` are still accepted where they arrive.
- The automatic generation path, unused since 0.5, is removed: the audio stage always runs as reviewable generation inside the workflow. A queued job of a removed kind fails as `unknown_job_kind`.

## Documentation

The guides describe what 0.16 keeps and why: what a restore, an edit and preparing again carry, block IDs and `previous_segment_id`, audio reuse after a preparation, the acknowledgement, the text pipeline cache, the first start after an upgrade, and what deleting a run removes.

## MCP

MCP 0.9.0.

- The edit tools warn with `speech_plan_segment_replaced` when an edit wrote a successor in the same revision, beside the existing `speech_plan_revision_forked`; in both cases `previous_segment_id` names the old block.
- While Pandrator prepares its library, MCP's sign-in and requests fail with `application_unavailable`, retryable, saying that Pandrator is getting ready, instead of "Manager could not authorise" or "Pandrator rejected the request".
- `pandrator_prepare_speech_plan` is titled "Prepare a reviewable speech plan" and says what it keeps; Segment narration's result includes `audio_reuse`.
- The workflow, audiobook and durable work guides and the narration reference are updated to the behaviour above.

The Manager is unchanged at 0.9.32.
