# Installing, updating and repairing

The Manager installs Pandrator's parts, updates them and starts the services.
`pandrator_manager_status` shows the installed parts, models and the revision;
`pandrator_manager_doctor` looks for faults and changes nothing.

## Installing, updating, repairing or removing a part

1. `pandrator_manager_status`: the ID of the part and the revision of the installation.
2. `pandrator_plan_component_change(kind="install", components, expected_revision)`; `kind` is also
   `update`, `repair` or `remove`. Each component is `{"component_id": "…"}`; to remove it,
   `{"component_id": "…", "present": false}`.
3. Show the person what the plan would do: downloads, disk space, which services restart.
4. `pandrator_execute_component_plan(plan_id, plan_digest, accepted_confirmations)` with what they
   agreed to.
5. `pandrator_get_work(work_id, work_type="manager_operation", wait_seconds=45)`. A first
   installation can succeed and still name parts in `left_out`: plan those again singly.

**A model for audio.cpp:** `component_id` is `audio_cpp` with
`options={"add_models": ["model-id"]}`, which keeps the others. The IDs come from
`pandrator_get_audio_cpp_catalogue`. `options={"models": [...]}` is the complete list: what is not
in it is removed. It does not start while Pandrator is working, and no work starts while it runs.
Afterwards `pandrator_refresh_tts_catalog`, then choose the model.

**A service hangs or has to be stopped:** `pandrator_control_runtime` with `action` `start`, `stop`
or `restart`, for the `application` or for `managed_services` with their `service_ids`. It ends
running work, so ask first. If it answers `unconfirmed`, the Manager took longer than a call
waits, as with a large model: see under `services` in `pandrator_manager_status` what runs, and do
not start it again.

## Who may do this

Changes need an Administrator with the scopes `app.admin`, `manager.read` and `manager.mutate`;
being Manager of a workspace is not enough. On a remote installation its operator must also have
allowed them (`PANDRATOR_ALLOW_REMOTE_MANAGER_MUTATIONS`). A refusal is final: do not look for
another way.

## When Pandrator does not run

On the same computer the Manager's tools work without the application: begin with
`pandrator_manager_doctor`. For a remote installation there can be a separate recovery access
(`remote-targets`), with an address and a permission of its own. It is used only when Pandrator
cannot be reached, never after a refusal.
