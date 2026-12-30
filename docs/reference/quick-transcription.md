# Quick transcription

Quick Transcribe accepts audio or video and returns TXT, SRT, or JSON without creating a session, source-library entry, or permanent artifact. The Home shortcut and **Quick Transcribe** navigation item open `/transcribe`. You can upload a file or record from your microphone, preview it locally, and then transcribe it.

Recognition uses the configured STT defaults, worker queue, and shared ASR resource lock. Selecting another output format retrieves the same recognition result. It does not rerun ASR. Microphone capture needs HTTPS or localhost; file uploads also work where microphone capture is unavailable.

The new automatic default resolves the source language first, prefers supported
Parakeet routes, then Qwen and Whisper. Existing explicit engine selections are
kept. Automatic detection examines at most 15 seconds with a pinned CPU model;
uncertain audio requires an explicit language.

## Qwen3 recognition

Qwen3 ASR runs through managed CrispASR 0.8.40. Selecting it downloads the chosen 0.6B or 1.7B Q8 model when needed. Timed output automatically adds Qwen3 Forced Aligner for its 11 supported languages, or Canary CTC for supported fallback languages. Recognition coverage alone does not guarantee word alignment. Silero VAD follows the transcription defaults and is enabled by default; speech is processed in bounded chunks. Caption-only alignment and alignment of MOSS turns continue to use their existing separate aligner paths.

Qwen TXT-only requests can use recognition languages without loading a forced
aligner. An untimed result offers TXT, with no invented SRT/JSON timings. Prepare
a separate timed result explicitly when a supported alignment route is available.

Optional HTDemucs four-stem Q8 isolation uses an approximately 62 MB model;
BS-RoFormer and Mel-RoFormer remain available. Isolation is off by default and
preserves the original recording. It can take longer than the recording on
slower backends. The default separation timeout scales with recording length
(at least one hour, at most 24 hours); an explicit operator timeout remains
authoritative.

## Azure Speech MAI-Transcribe-2.5

In **Providers & services → Speech services → External → Transcription**, open
**Compatible service profiles** and add **Azure Speech · MAI-Transcribe-2.5**.
Use an Azure Speech endpoint in a
[supported region](https://learn.microsoft.com/azure/ai-services/speech-service/mai-transcribe#supported-regions-for-mai-transcribe-2-and-mai-transcribe-25).
East US is supported; East US 2 is not listed for this file API. If the
workspace has MAI-Transcribe-2 configured, Pandrator pre-fills its endpoint and
can reuse the workspace's Azure Speech database credential. Azure Speech
selects the model per request and bills usage through that Speech resource.
A separate Foundry deployment is unnecessary.

Select MAI-Transcribe-2.5 in Quick Transcribe, or pass
`engine: "azure_mai_transcribe_2_5"` to the API or `pandrator_transcribe`.
The engine supports automatic language detection, 65 explicit languages and
native word timings. The Pandrator adapter does not provide speaker diarization.
Adding the connection does not change the workspace default engine.

## Lifetime and limits

- Sources: up to **256 MiB**, with at most **two hours** of audio. Browser recording stops at two hours.
- Uploads expire after one hour if not submitted. Submitted work has a 24-hour deadline; the normal queue and worker must be running.
- Completed results remain available for **one hour**. Failed/canceled work is also cleaned up. Working audio is removed after processing; original caller files are never deleted.
- Delete removes temporary files immediately when idle; running work is canceled before its files are removed. A cleanup loop runs every 30 seconds in the application process and on startup. Expired results are immediately inaccessible even before the next sweep.
- These operations use temporary disk storage. Compact job/idempotency metadata can remain, but transcript content is not written into generic job result history or captured job logs.
- Each result belongs to its authenticated principal. Another automation client's token cannot retrieve or cancel it. The owner browser sessions share the application's owner identity.
- Local versus cloud processing follows the configured/selected STT service. A quick operation does not change provider settings or silently select a different provider.

## One-request HTTP upload

The multipart endpoint accepts a `file` and an optional JSON-encoded `options` field. Supply a stable `Idempotency-Key` for the exact input/options; reuse it on connection failure.

```bash
curl -H "Authorization: Bearer $PANDRATOR_TOKEN" \
  -H 'Idempotency-Key: quick-note-20260908-001' \
  -F 'file=@note.m4a' \
  -F 'options={"format":"srt","language":"auto"}' \
  'http://localhost:8097/api/v1/transcriptions?wait_seconds=30&response=raw'
```

With `response=raw`, completed requests return the selected transcript with its content type. Otherwise the response is a JSON status envelope. If work is still pending, HTTP `202` returns an `id` and `job_id` to retrieve later. A terminal failure is reported in the envelope's `status` and `error`; it is not returned as transcript text. Waiting is bounded to 30 seconds and does not cancel unfinished work.

Options: `format` (`txt`, `srt`, `json`), `language`, `engine`, `model_quantization`, and `compute_backend` (`auto`, `cpu`, `cuda`, `vulkan`, `metal`). Omitted recognition options inherit the configured defaults. Arbitrary provider URLs, credentials, executable paths, and server filesystem paths are not request parameters.

## Resumable HTTP upload

1. `POST /api/v1/transcriptions` with JSON `{filename, size_bytes, sha256, ...options}` and `Idempotency-Key`. This allocates a temporary upload and returns `id`, `chunk_size`, and `next_chunk_index`.
2. `PUT /api/v1/transcriptions/{id}/chunks/{index}` with the binary chunk. Chunks are 8 MiB except the final remainder. Send them in order. An identical chunk replay is accepted; different bytes at an existing index return a conflict.
3. `POST /api/v1/transcriptions/{id}/start` with `{"wait_seconds":30}`. The server verifies the assembled SHA-256 and submits exactly one job. Repeated starts reuse it.
4. `GET /api/v1/transcriptions/{id}?wait_seconds=30&format=txt` retrieves status and, when small enough, an inline result.

Replaying the metadata request with the same idempotency key returns the current upload/job. Different input metadata with that key returns `409`. Reusing an expired/deleted operation before its idempotency retention ends returns `410`; use a new key for a new transcription.

`POST /api/v1/transcriptions/{id}/cancel` cancels processing. `DELETE /api/v1/transcriptions/{id}` cancels if necessary and deletes temporary data. Reads require `app.read`; the dedicated transcription mutations require `app.run`. Browser requests use the normal CSRF protection.

## Results

`GET /api/v1/transcriptions/{id}/result?format=srt` downloads the complete result. The download is authenticated and not publicly shareable.

The status envelope includes `result_available`, `inline_result`, `result_url`, `expires_at`, progress, and status. Inline content is limited to 32 KiB; a larger result is omitted in full, never silently truncated. Download it, or use:

```text
GET /api/v1/transcriptions/{id}/result?format=json&offset=0&limit=16000
```

This returns `{format, content, offset, total_chars, next_offset}`. Offsets count decoded Unicode characters. Follow `next_offset` until null and concatenate `content` to reconstruct the complete result. For JSON, the paged content is serialized JSON text, not a fragment of a parsed object.

TXT contains plain transcript text. SRT uses Pandrator's existing subtitle composer. JSON uses `pandrator.transcript.v1`, with normalized segments, available words/timestamps/speakers, language, actual engine/compute backend, and a plain `text` field. Missing metadata is not fabricated.

## MCP

`pandrator_transcribe` hides the upload/start sequence:

```json
{
  "source": {"kind":"local_file","root_name":"recordings","relative_path":"meeting.m4a"},
  "format":"srt",
  "language":"auto",
  "wait_seconds":30,
  "idempotency_key":"meeting-transcription-001"
}
```

The path is relative to a configured named root **on the MCP host**. The MCP adapter opens and uploads that file; the Pandrator application may be on another machine. Existing named-root and symlink restrictions apply. Use `pandrator_browse_local_sources` to inspect configured roots.

For small clips, use `{"kind":"base64","filename":"note.webm","data":"..."}` as the source. Base64 input is limited to 8 MiB decoded. Prefer local files for larger sources so audio bytes need not pass through a language model's context.

Follow up with `pandrator_transcription_get`, `pandrator_transcription_result`, `pandrator_transcription_cancel`, or `pandrator_transcription_delete`. The result tool exposes bounded text pages. All calls use the normal MCP result envelope and the configured authenticated application target.

Live streaming captions, transcript editing, and promotion into a permanent session are outside this workflow's first version.
