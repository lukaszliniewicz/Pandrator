# Pandrator 0.18.3 changes

Changes since [0.18.2](release-notes-0.18.2.md). Connection settings need the workspace manage role.

## Updating

- **No database changes.** 0.18.2 opens the library as before, so going back needs no restore.
- **The Manager (0.9.34) and MCP (0.9.3) are unchanged**, and no speech engine or model changes.

## Connection settings need the workspace manage role

- **The rule.** A user or token may add or change a connection field (as [0.18.2](release-changes-0.18.2.md) defines them) only with `app.credentials.write` and the manage role on the workspace whose settings and credentials the value is used with. Host fields keep their own rule; trusted internal callers are unchanged.
- **Where it is checked.** Every project settings section, on replace and patch, against the project's workspace; workspace settings, which already needed the manage role; the project speech settings policy; and the inline settings of agent runs, stage runs, workflow plans, generation plans, runs, admissions, previews and output assemblies (the project's workspace), RVC conversion and training (the local-tools workspace) and voice-sample transcription (the `workspace_id` given, otherwise the voice's own workspace). Every inline route names its workspace, and a test fails if one does not.
- **What stays allowed.** Resubmitting a value the project already stores, editing unrelated settings, and selecting existing connections. Outside the original workspace a project's speech settings still cannot configure a connection for anyone, managers included (422, as before).
- **Inherited values.** When someone who may not set connection fields saves a section, a connection field that only repeats the value the project inherits is not stored; inside a list, the whole list is left out when it repeats the inherited one exactly, so that it keeps inheriting.
- **Tokens.** A token uses its user's manage role only when it holds `app.read` and `app.write`, so it sets connection fields only with those and `app.credentials.write`. A generation admission queued before the update by a token without `app.write`, with a connection in its speech overrides, is refused when it is prepared; submit it again with a token that holds `app.read`, `app.write`, `app.run` and `app.credentials.write`, for a user who manages the workspace.
- **What a refusal looks like.** 403 `scope_denied` with `required_scope` `app.credentials.write` and the field paths, never their values; `required: workspace_manager` when the scope was held but the role was not. In the original workspace, selecting a speech connection in a project's speech settings without the scope or the role now gets this 403, naming the fields, instead of 422 `validation_error`.

## Tests

- `tests/test_connection_field_scope.py` covers members and managers, by browser session and by token, on stored sections and every inline route, resubmitted and inherited values, the voice's workspace and the route wiring. `tests/test_voice_transcription_workspace_access.py` and `tests/test_generation_workspace_access.py` follow the new refusals.
