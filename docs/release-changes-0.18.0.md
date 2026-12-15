# Pandrator 0.18.0 changes

Changes since [0.17.0](release-notes-0.17.0.md). A translation branch can be held for an outside review, its outputs report the translation they came from and can be rebuilt from it without a model call, and seven defects in review links are fixed.

## Updating

- **Two small database migrations.** Migration 0096 adds `rejection_note` to link submissions and moves their unique key to `(link_id, request_key)`, first rewriting any existing duplicates so the key can be created. Migration 0097 adds the `translation_branch_holds` table. As with every upgrade, the databases and settings are first copied to `backups/pre-web-<date and time>` in the data folder, and an upgrade interrupted part way is finished on the next start.
- **Pandrator 0.17 cannot open the upgraded database**, because it does not know these migrations. To go back, restore the copy.
- **The Manager is unchanged** (0.9.34), and no speech engine or model changes.

## Review holds

- **`POST translation-branches/{id}/holds`** holds a branch while a review is under way. A hold names its holder, a reference and a label, and may expire. Creating one is idempotent on its request key for as long as the hold lives, and the answer reports any work still open on the branch.
- **What a live hold stops.** Every new job on the branch's session, except subtitle exports and a `refresh_outputs` job whose overrides name every live hold and carry a note. It also refuses dispatch-run creation, submit and finalise. A queued job the hold does not admit fails when it is claimed.
- **`POST translation-branches/{id}/holds/{hold_id}/release`** releases a hold with a note, checked against the hold's revision.
- **`GET translation-branches/{id}/holds`** lists live holds; `include=all` adds released and expired ones, with their notes, attributions and overrides.
- **The languages page** shows a branch's live holds. Whoever made a hold, the workspace owner or a manager can release it with a note.
- Holds are not copied with a project.

## Outputs and their translation

- **`GET translation-branches/{id}/outputs`** lists a branch's dub audio, dub video and subtitles, each with the translation it was made from.
- New outputs are stamped with that translation when they are made. For older ones it is derived from the assembly's plan revision, and a dub video takes its audio's, or none.
- **An output reports the translation it plays.** A dub's comes from its speech alone, or none; a source-only output's from the recording; a subtitle's from the subtitle. An output with none is recorded as none, so nothing made from it later picks up the translation of a recording beneath a dub.
- **Passages pair with the English they were translated from**, following same-session translation parents, so after a correction run or a review write the input shown is the English, not the previous translation.

## Refresh from the reviewed translation

- **`refresh_outputs`** is a new project operation that rebuilds a branch's dub audio, video and subtitles from its reviewed translation without any model call.
- **The preview refuses** a translation that has moved since, a live hold that no override covers, a speech plan that is not reviewed or does not match the translation, and a dub video the session would have to ask about.
- **Running it checks all of that again**, records each override with its note and attribution, reserves the generation resources, and generates only the blocks that are out of date. A child step fails rather than stamp an output with a translation it was not made from.
- Exports check that the selected translation is still current before they publish.

## Review links

- **Unsent corrections are kept.** A link reviewer's corrections survive a reload, kept in the browser for that link and target. The downloaded file carries its link and submission key and can be loaded back; a file for another link or target is refused with a plain message.
- **Reviewers can see their submission.** `GET public-links/{id}/submissions` and `.../{submission_id}` return the visitor's own latest submission and, when it was rejected, its note, scoped to the link and the visitor's session.
- **A changed subtitle is flagged.** The preview reports `target_is_head` and `head_revision`, and the page warns when the subtitle has changed since the link was made. Submitting is still allowed.
- **A rejection can carry a note** of up to 2,000 characters, stored and shown to the visitor.
- **Races and retries.** A race inside acceptance answers 409 `submission_state_changed` and leaves nothing half done. Accept and reject honour `Idempotency-Key`: a replay returns the stored answer, and a different body answers 409 `idempotency_key_conflict`. A submission retried after renewed access replays the first instead of making a second.

## MCP 0.9.3

- **`pandrator_create_translation_branch_hold`**, **`pandrator_release_translation_branch_hold`**, **`pandrator_list_translation_branch_holds`** and **`pandrator_list_translation_branch_outputs`** cover holds and outputs.
- **`pandrator_preview_translation_project_operation`** accepts `refresh_outputs` with the outputs to rebuild, the expected translations and any hold overrides with their note.
- The link submission review tool accepts a rejection `note`, and refuses one on acceptance.
