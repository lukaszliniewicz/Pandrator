# Pandrator 0.18.2 changes

Changes since [0.18.1](release-notes-0.18.1.md). One fix: which actors may set the settings that reach beyond a workspace.

## Updating

- **Who should update first.** Anyone who gave an API token with `app.write` or `app.run` to another person, service or agent, MCP tokens included.
- **No database changes.** 0.18.1 opens the library as before, so going back needs no restore.
- **The Manager (0.9.34) and MCP (0.9.3) are unchanged**, and no speech engine or model changes.

## Connection and host settings need the credentials scope

- **What was wrong.** The provider and credential routes require `app.credentials.write`, but a token holding only `app.write` or `app.run` could still set connection definitions, endpoints and base URLs, credential references (including `env:`, `keyring:` and `file-path:` values) and executable and file-path settings, by storing them in a project's or workspace's settings or by sending them inline with a run, a plan or a preview.
- **Connection fields.** Connection catalogues (`provider_configs`, `service_configs`, `llm_provider_configs`, `openai_audio_endpoints_json`), endpoints and base URLs, credential references, host references under any key, and voice references other than the inline audio Pandrator writes itself now need `app.credentials.write`, in every workspace, the original one included.
- **Host fields.** The audio.cpp, CrispASR and Qwen aligner executables, their cache and model paths, a VAD or CTC aligner model given as a file rather than by name, ffmpeg, ffprobe and the book font can be set only by the instance's administrator in the original workspace. A run uses them only from that workspace's settings; the host CLI may still pass them inline.
- **What stays allowed.** Selecting an existing connection, provider, model, voice or saved endpoint. A field counts only when its value differs from what the project already resolves, so resubmitting a stored value is fine, and a token can edit unrelated settings after the owner configured a connection.
- **Where it is checked.** Every project settings section, on replace and patch; workspace defaults, service catalogues and credential keys; the inline settings of generation plans, runs, admissions and previews (every section of both overrides), output assemblies, stage runs, workflow plans, agent runs, RVC conversion, training and voice-sample transcription; settings resolution, quick transcription (when started, and again in the worker) and the media-edit render at run time; and project copies, which no longer carry either kind of field. A workflow plan checks that the caller may run the project before it reads the overrides.
- **What a refusal looks like.** 403 `scope_denied`, with `required_scope` (or the administrator requirement) and the paths of the fields, never their values. A project copy is refused differently: its preview lists a `destination_binding_required` blocker naming the settings section, and submitting it answers 409 `copy_not_ready`; neither names the fields. Starting a quick transcription checks its saved settings for host fields, which pass only from the original workspace's trusted settings, and, in a workspace without host access, the selected cloud transcription service; a refusal is the same 403 and keeps the upload. Start it again once the service is cleared, or, for settings saved before this release, delete it and upload again. If the service gains a host field after the transcription was started, or a job holding one was already queued when Pandrator was updated, the job fails with `transcription_failed`.
- **audio.cpp voice references.** Only the inline audio form Pandrator writes is sent; a path, URL or other reference form is refused.
- **Collaboration mode.** An executable, model file or font path stored in a workspace other than the original one before this release makes runs in its projects refuse until it is cleared, through the project's or workspace's settings as usual; runs then use the installed defaults.

## Quick transcription status

- A quick transcription whose job failed or was canceled keeps reporting `failed` or `canceled` after its inputs are cleaned up. Before, cleanup marked it finished, and its status read `succeeded` with no transcript.

## Security log

- When Pandrator runs as a service its stdout is a pipe, which Python buffers, so security events could wait in memory and be lost with the process. The stdout sink now flushes after each event.

## Tests

- `tests/test_connection_field_scope.py` covers the classifier, the changed-only comparison, every route above for tokens with and without the credentials scope and for the owner's browser session, the MCP's own request shapes, host fields across workspaces, project copy, audio.cpp references and the security log read through a real pipe.
