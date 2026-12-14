# Pandrator 0.17.0 changes

Changes since [0.16.2](release-notes-0.16.2.md). Subtitle revisions record who made them, saves are checked against the newest revision, and translation branches can be read and corrected passage by passage through the API.

## Updating

- **One small database migration.** Migration 0095 adds `attribution_json` to `document_revisions`. As with every upgrade, the databases and settings are first copied to `backups/pre-web-<date and time>` in the data folder. The step only adds a column, so it takes seconds on any library, and an upgrade interrupted after the column was added is accepted as done on the next start.
- **Pandrator 0.16 cannot open the upgraded database**, because it does not know migration 0095. To go back, restore the copy.
- **The Manager is unchanged** (0.9.34), and no speech engine or model changes.

## Who made each revision

- **Every review save records its author.** The actor comes from the request's credentials, never from what the request says about itself: the signed-in browser user, a token, or a shared project link. A token may also state on whose behalf it writes (a named person, or a model) and add a note.
- **What counts as reviewed.** A browser save on the owner's screen, a write a service states as a person's, and a token write naming no one else (the owner's own act) count as reviewed. A write stated as a model's does not. Imports and rebuilt source passages record the actor only.
- **Copies keep it.** Forks and project copies keep each revision's attribution, taken only from the revision whose text they copy. A project copy queued before the upgrade still completes: its revisions read as unattributed.
- **The subtitle review screen** shows one plain line per version: your own name, a person's name (with "through the IARF Network" when that service wrote it), "A model", "Saved in Pandrator", "Saved through a token" or "Saved through a link". Revisions made before 0.17.0 show nothing.
- **A saved review is kept without the reviewed flag.** Continuation no longer runs a saved correction or translation again only because it is not marked reviewed: a saved passage or cue edit counts too. A translation in another target language still runs again, and `rerun_stages` still replaces it.

## Saving subtitles

- **A save could silently undo a newer revision.** A save was checked against the revision it was prepared from, never against the document's newest. A save based on revision 3 that arrived after someone published revision 4 became revision 5 built from 3, and revision 4's changes disappeared without a conflict. Two tabs, or a person and an agent, could do it. A save is now refused unless its base is the newest revision or the one selected as the stage's output, so deliberately working from an older version still works.
- **The subtitle review screen.** An earlier version added as a comparison column is read-only, with **Use this version** to make it the output, after which it can be edited. Edits typed while that choice is being saved are kept. A save refused because the screen is out of date says so in plain words and keeps the edits in the form.
- **A retried save keeps its result.** Retrying a save that had already completed, with the same request key, returns the completed result instead of a conflict.

## Translation branches

- **The selected translation.** `GET translation-projects/{id}` reports each branch's selected translation (the explicit selection, else the current one) with its revision and hashes, instead of the newest. A branch with nothing selected has no head.
- **`GET translation-branches/{id}/passages`** returns the selected translation's passages, paged, each with its English and text hashes; `artifact_id` reads an older revision. A branch with no selected translation answers 404.
- **`POST translation-branches/{id}/passages`** writes some passages only. It needs an `Idempotency-Key` and names the head it was made from and each passage's text hash.
  - A passage whose text changed since is refused with its current text. With `rebase: "passages"`, passages whose text still matches apply onto a newer head; otherwise a moved head answers 409 `head_moved`.
  - A passage whose time window moved counts as gone, because cue edits renumber passages by position.
  - A change to a review state or note must name the current text's hash too.
  - A race with another writer is planned again once, and the selected translation is checked again inside the transaction that publishes.
  - A write that changes nothing creates no revision but keeps its key. `dry_run` answers without writing.
  - A conflict answer quotes current text only to a caller who may still edit the branch.
- **`GET translation-branches/{id}/revisions`** lists the revisions newest first and marks the selected one.
- The three routes are described in `openapi.json` and the generated web types, error answers included. They need `app.read`, and the write also `app.write`.

## Exports

- Subtitle exports and the export manifest record the translation artifact and revision they were made from.

## MCP 0.9.2

- **`pandrator_import_subtitles`** compared an absolute file name with the approved folders without resolving it, so a path through `..` or a symbolic link inside a folder could leave them. The path is now resolved first, as relative names already were.
- **`pandrator_preview_subtitle_passages`** returns each revision's attribution.
- **`pandrator_patch_subtitle_passages`** follows the save rule above and reports a refused save as `revision_conflict`.

## Other fixes

- **The cast panel's recording comparison ran twice** when a settle timer fired after the comparison that closing the dialog starts. A failed comparison can be retried from the panel.
