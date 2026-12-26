# Troubleshooting

Start with the smallest layer that can explain the failure. Reinstalling
everything first destroys useful evidence and is an impressively expensive way
to discover that a port was occupied.

## First checks

1. Confirm the intended Manager workspace and Pandrator data root.
2. Reopen Manager and inspect active or recently failed operations.
3. Check free disk space and whether another process owns the required port.
4. Run the relevant readiness or `doctor` check.
5. Download diagnostics before repair or removal.
6. Retry only after identifying whether the preceding action is still running.

## Manager does not open Pandrator

- Confirm that the launcher discovered the expected workspace.
- In Manager, inspect Pandrator's installed state and runtime status.
- Start or repair Pandrator through a reviewable action rather than launching a
  Python module from an arbitrary environment.
- On Linux, try `APPIMAGE_EXTRACT_AND_RUN=1` if AppImage mounting fails.
- On a headless host, use `--no-open` and the printed URL instead of expecting a
  desktop browser.

If the local application is unavailable, the Manager recovery interface still
runs independently. Exact commands are in the
[Manager guide](../../pandrator_manager/README.md).

## Independent jobs wait behind a long generation

Each worker runs one main job at a time, and a running job is never
interrupted. When it chooses the next one, short work goes first: preparing
narration text, and generating or regenerating 25 passages or fewer that you
named one by one. Short work does not overtake a job that has already waited 15
minutes, or earlier work in the same project. Exports, timing previews and
preparing a speech plan run in a second lane beside the main job. A speech plan
whose language model runs on this computer waits for the graphics card, as
speech does. That second lane also runs one job at a time, so preparing a long
book's speech plan can delay an export.

Managed installations start one worker by default. To enable two independently
supervised workers, set `PANDRATOR_WORKER_COUNT=2` in the environment used to
launch Manager or the headless installer. Supported values are `1` and `2`.
Let active work finish, stop the application through its normal controls, then
restart with the chosen configuration. Setting `1` restores the default.

Two workers can overlap cloud speech, local speech and CPU exports in different
projects when their resource claims are independent. A shared model endpoint,
the default GPU, or conflicting work in one session still causes a wait. A
resource wait does not spend a job attempt. A second worker keeps an additional
application process in memory; keep one worker on constrained machines.

Worker count does not increase a provider's quota. Keep aliases for the same
service under one configured identity, and account for shared remote quotas
when configuring additional providers. Inspect existing work before retrying;
starting another generation is not a remedy for resource contention.

## Assembly or export is waiting for storage

A job with `storage_pressure` stays queued with its original ID and pinned
inputs. Its progress detail gives an estimate of additional working space,
current free space, reservations held by other active work and safety headroom.
Completed takes and source files are retained. Free space on the affected
filesystem and observe that same job; it checks again after 60 seconds. You can
cancel the queued job through the normal controls.

Assembly, soundtrack, sound-mix and media-export checks use their actual working
and destination filesystems, including the database filesystem. Concurrent jobs
reserve estimated remaining bytes under their existing leases. Estimates include
intermediate copies and a margin; quality-based video encoding has no exact size
forecast. These checks are not operating-system preallocation and cannot prevent
another application from consuming disk space during a render. Book-video,
PDF/bundle creation and model downloads are outside this admission check.

Do not start another generation or delete referenced source/take files to recover
from a storage wait. Review expendable outputs through the normal project tools;
removal refuses outputs still used by sources, takes or active work.

## Pandrator says that the database is busy

Only one change at a time can be written to Pandrator's database. A change waits
up to 30 seconds for its turn, and a job's change up to two minutes. After that:

- A page or the MCP answers `database_busy`. Check whether the change was saved
  before you repeat it.
- A job fails with `database_busy`. What it had already saved is kept, so run it
  again to continue.

This is usually a sign of a slow or overloaded disk. The server's and the
worker's logs name the cause: `Slow database write` is a change that kept others
waiting, with its duration and the work it belonged to. `Slow disk` is a saved
change that waited for the disk and held up nobody else. Let other heavy disk
work, such as backups and large copies, finish before a long run, or move the
data folder to a faster disk.

## Windows permission errors during Manager setup

Manager 0.9.23 and earlier can select the wrong Windows account when shell tools
set `LOGNAME`, `USER`, or `LNAME`. The resulting permissions can cause an
access-denied error while hashing a copied launcher or reopening the workspace's
`bin` directory. Manager 0.9.24 fixes issue #116 by identifying the account through the
Manager process's Windows access token, then replaces the protected path's access
list with full control for that account. It does not trust any username environment
variable, grant access to Everyone, change ownership, or request elevation.

Download Manager 0.9.24 or newer. An older published executable is not
updated merely by updating the Pandrator application package. Existing inaccessible
paths may still stop startup before the protection helper can run. Preserve the
workspace and its `data` directory; do not delete sessions or recursively reset
permissions over the workspace, user profile, or drive.

For an affected installation, record `whoami /user` and the ACL of the exact path
shown in the error. In PowerShell, use `$env:USERNAME` rather than `%USERNAME%`.
Request targeted permission recovery for the confirmed Manager-owned path, or test
the fixed Manager in a new empty workspace. Recovery must use the intended Windows
account; launching as a different administrator would protect files for that
administrator instead. Explicit permissions on already-protected descendants are
not silently rewritten by repairing a parent directory.

## A local service is unavailable

- Confirm that the component is installed for the selected compute variant.
- Review service status and readiness, not merely whether a process exists.
- Check GPU/backend compatibility and memory pressure.
- Repair an incomplete environment through Manager.
- Test a smaller model or CPU path where supported.
- Include the component ID, compute backend, quantization, and diagnostics in a
  support request.

**Slow to answer** means that the service is running but has not answered
Manager's checks in time, usually because the disk is busy or memory is short.
Manager restarts it after two minutes without an answer. While it starts another
service it cannot ask, so such a gap counts for 15 seconds at most and the whole
wait can take longer. A service that has stopped, or refuses connections, is
restarted within seconds. For a week after an automatic restart, the service's
card shows when it happened and why.

Do not hand-edit a managed virtual environment or active runtime slot unless
you are debugging source code and are prepared to discard it.

## A job appears stuck

Closing the browser does not stop a durable job. Reopen the session and inspect
work status, progress events, and last error. Check whether the worker is
running with the same data root as the web process. Cancel only when the job
reports cancellation is supported.

The home page and **Activity & logs** show running and queued jobs separately,
including the kinds of running work. Transcription can share the queue with
exports and other jobs. Worker health appears separately: unknown health does
not mean the worker has stopped, and running/queued counts do not measure free
capacity. Inspect the running work and worker status before treating a queued
job as a failure.

For cloud providers, distinguish a slow request from provider authentication,
quota, timeout, and rate-limit failures. For local models, inspect service
readiness and resource use.

A stage that is already queued or running is not run a second time. Wait for its
job to finish, or cancel it in **Activity & logs** or with
`pandrator job cancel`, then run the stage again. The API answers
`stage_already_running` and gives the job's ID. Exports are not limited this way.

## Document extraction or cleanup looks wrong

- Confirm that the selected source is the intended original or derived file.
- For PDF, compare automatic, forced, and disabled OCR on representative pages;
  set a concrete OCR language and keep DPI within 120–400.
- Inspect PDF columns, page joins, repeated margins, contents removal, and
  chapter markers separately. OCR does not repair every layout decision.
- For EPUB, confirm spine order, navigation, front/end matter, notes, image
  captions, and `[[Chapter]]` markers.
- Treat a structured-EPUB fallback warning as reduced evidence, not silent
  success; review the complete cleaned text.
- Confirm Calibre and `ebook-convert` are available for DOCX or MOBI.
- If model-assisted cleanup fails or reaches its budget, inspect its diff,
  typed operations, validation warnings, and provider error before adding more
  turns.

Do not rerun generation until the intended cleaned-text artifact and prepared
narration revision are selected. The
[document-ingestion reference](../reference/document-ingestion.md) explains
format branches, controls, artifact boundaries, and recovery in detail.

## Transcription or subtitles look wrong

- Set a known language instead of automatic detection when possible.
- Add supported vocabulary hints for names and domain terms.
- Inspect word alignment, diarization, VAD, and chunk seams separately.
- Compare the normalized transcription with the initial display-cue revision.
- Review speaker changes, overlaps, hard silences, fast cues, and media ends.
- Correct source-language recognition errors before translation.

The [subtitle pipeline reference](../reference/subtitle-pipeline.md) explains
which settings affect STT, cue composition, LLM batches, and speech blocks.

## Passive dispatch does not advance

- Inspect run state and active batch metadata.
- A current lease may belong to another worker or idempotent replay.
- Renew a slow batch before expiry; release it when abandoning work.
- Use only the stable cue IDs and actionable cues returned by claim.
- Repair validation errors under the still-valid lease rather than creating a
  new run.
- Treat source/output conflicts as evidence that a selected revision changed.
- If finalization is transiently incomplete, retry the same final submission
  with the same idempotency key.

See [passive dispatch](../guides/passive-dispatch.md) for the state model.

## MCP cannot connect

Run, in order:

```text
pandrator-mcp target list
pandrator-mcp target test TARGET
pandrator-mcp doctor --target TARGET
pandrator-mcp print-config
```

Check that the host launches the exact stdio command generated for the pinned
target and that no token or origin was pasted into model-visible arguments.
For remote targets, verify DNS zone, TLS, configured origin, identity pin, and
scope. An intentional rebuild requires owner verification and deliberate
re-enrollment; do not bypass an identity mismatch.

## Export fails or looks different

- Confirm the selected subtitle revision and selected audio take for every
  segment.
- Confirm the requested container supports the chosen codecs and tracks.
- Check FFmpeg availability and diagnostics.
- Inspect a small output in an external player before a long final render.
- For M4B, verify chapters, metadata, cover, and assembled audio first.
- For video, distinguish soft from burned subtitles and original, mixed, or
  replacement audio.

## Prepare a useful issue

Open a [GitHub issue](https://github.com/lukaszliniewicz/Pandrator/issues) with:

- operating system and architecture;
- Pandrator, Manager, and affected component versions;
- workspace topology: local, headless, LAN/VPN, or HTTPS;
- session kind and selected provider/model/backend;
- exact action and smallest reproducible sequence;
- expected and actual result; and
- the reviewed **Download diagnostics** archive when relevant.

Diagnostics exclude known credential stores and redact known sensitive fields,
but third-party logs may still contain media names, paths, or provider detail.
Inspect every archive before sharing it publicly.
