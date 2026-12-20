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
