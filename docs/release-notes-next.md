# Next release

## Jobs

- A finished job keeps its last log lines when another write happens at the
  same moment, including the job's own heartbeat. They were saved in one
  attempt that gave up at once if the database was busy, so a job's activity
  could show none of its logs. They now wait up to half a second for the
  database; the job's completion, saved right after, already waited for it.
- A busy computer no longer makes a healthy worker lose its job. A worker
  renews its job's lease every five seconds by writing to the database; when
  another write held the database for about half a minute, or the worker
  itself was starved of CPU, the job was failed as if its worker had stopped,
  often an assembly or a mux after all the speech was done. A worker now
  keeps a small record beside the database that shows it is still running,
  and its job is kept for up to five minutes without a renewal. A job whose
  worker has really stopped is still failed, or retried, after 30 seconds.
- A worker restarted under the same name, as the Manager does, frees the
  jobs and services its previous process held instead of waiting for them.
- When the worker running a replacement for some blocks stops, the run it
  paused continues, as it does when the replacement fails; it used to stay
  paused.
- The worker process copies the database's write-ahead log in the
  background, as the server does, so its own writes no longer pause for it.

## Speech recognition

- Add Azure Speech MAI-Transcribe-2.5 for transcription and subtitle evidence.
  It supports native word timings and 65 languages. See
  [Quick transcription](reference/quick-transcription.md#azure-speech-mai-transcribe-25)
  for setup and how to reuse an existing Azure Speech connection.
- Quick transcription now uses the transcript style saved on an Azure MAI
  connection. The built-in default used to replace it, so a connection set to
  Verbatim still produced a cleaned-up transcript.
- Azure MAI requests accept the compact and legacy language codes the language
  list already accepted, such as `ptBR`, `zhcn` and `iw`. They used to fail
  with an unsupported-language error.

## Voiceover

- A voiceover whose speech was planned from an edited recording now exports
  over that edit's render even when the project has no media-edit plan of
  its own, as after a copy that left the media behind. If the render is
  missing, a video export, or an audio export that keeps the original
  sound, refuses instead of using the uncut recording, which had put speech
  timed to a 1:25 edit over the 1:56 original. A **Voiceover only** audio
  export, which uses neither, still goes ahead.
- Early-finish repair now runs after the first generation from the
  Generate button (**Refresh changed audio**) and after **Continue
  unfinished audio** before any block has audio. Those starts render every
  block but named each one, which repair took for a partial selection, so
  repair was skipped while the run history said it would run. A run that
  keeps earlier audio for some blocks, or renders blocks picked by hand, is
  still partial and gets no repair, and the history now says so.
- A voiceover project with corrected subtitles can export before any speech
  is generated. Its output defaults named the corrected track as a
  selection of its own, which no export accepts, so the export was refused
  with "subtitle_selection must be auto, source, translation, or dual".
  The corrected track is now the source selection, as the export screen
  already treated it.
- Editing the spoken text of a single block now marks the finished assembly
  out of date, as a batch edit already did, so an export can no longer pick
  up audio that does not match the text.
