# Next release

## Jobs

- A finished job keeps its last log lines when another write happens at the
  same moment, including the job's own heartbeat. They were saved in one
  attempt that gave up at once if the database was busy, so a job's activity
  could show none of its logs. They now wait up to half a second for the
  database; the job's completion, saved right after, already waited for it.

## Voiceover

- A voiceover whose speech was planned from an edited recording now exports
  over that edit's render even when the project has no media-edit plan of
  its own, as after a copy that left the media behind. If the render is
  missing, the export refuses instead of using the uncut recording, which
  had put speech timed to a 1:25 edit over the 1:56 original.
- Early-finish repair now runs after any start that renders every block,
  including the first generation from the Generate button (**Refresh changed
  audio**) and **Continue unfinished audio** before any block has audio.
  Those starts named every block, which repair took for a partial selection,
  so repair was skipped while the run history said it would run. A run that
  keeps earlier audio for some blocks is still partial and gets no repair,
  and the history now says so.
- Editing the spoken text of a single block now marks the finished assembly
  out of date, as a batch edit already did, so an export can no longer pick
  up audio that does not match the text.
