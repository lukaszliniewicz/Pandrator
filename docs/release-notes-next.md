# Next release

## Jobs

- A finished job keeps its last log lines when another write happens at the
  same moment, including the job's own heartbeat. They were saved in one
  attempt that gave up at once if the database was busy, so a job's activity
  could show none of its logs. They now wait up to half a second for the
  database; the job's completion, saved right after, already waited for it.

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
