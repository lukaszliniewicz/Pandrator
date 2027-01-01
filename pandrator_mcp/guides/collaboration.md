# Teams, accounts and shared projects

Pandrator begins as **Solo**, for one person. With collaboration switched on, everyone has an
account and teams have **workspaces**. Projects from before stay private.

There are two kinds of rights. An **Administrator** looks after the installation: accounts, missing
models, sharing. In a workspace a **Manager** decides who belongs to it; **Members** make, edit, run
and export everything in it. An Administrator does not see other people's projects by that right.

## Whose identity you use

Each person connects their own assistant: `pandrator-mcp target login NAME` opens the browser, where
they sign in, look at the scopes and approve the workspaces. Never share the access of the
installation's owner. `pandrator_get_target_status` shows the scopes that were granted and the ones
that are missing, but not who is signed in.

| To | Scopes |
| --- | --- |
| read | `app.read` |
| edit, manage members | `app.read`, `app.write` |
| make speech, translate, export | `app.read`, `app.write`, `app.run`; to stop work `app.cancel` |
| create or join a workspace | `app.read`, `app.write`, `app.workspaces.enroll` |
| manage accounts, collaboration, sharing | `app.admin`, with `app.read` and `app.write`, as an Administrator |
| plan and make changes to the installation | `app.admin`, `manager.read`, `manager.mutate`, as an Administrator |

If a scope is missing, the person signs in again and asks for the whole set they need. A scope is
not enough by itself: the workspace must be approved for this access and the person must belong to
it. Do not repeat a call that was refused.

## Working in a team

1. An Administrator switches it on: `pandrator_get_installation_mode`, then
   `pandrator_enable_collaboration`. They need a password first, set in Pandrator.
2. Accounts: `pandrator_list_users`, `pandrator_create_user`, `pandrator_update_user`.
   `pandrator_issue_user_password_reset` gives a secret link for setting a password. Hand it to the
   person who asked and nobody else.
3. `pandrator_create_workspace(name)`, or `pandrator_list_workspaces` for those that are there.
4. A Manager finds people with `pandrator_search_workspace_users` and invites them with
   `pandrator_invite_workspace_user`. An invitation holds for seven days;
   `pandrator_list_workspace_invitations` shows those sent and
   `pandrator_revoke_workspace_invitation` takes one back.
5. The person invited sees it in `pandrator_list_my_workspace_invitations` and answers with
   `pandrator_accept_workspace_invitation` or `pandrator_decline_workspace_invitation`.
6. Give `workspace_id` to `pandrator_create_session` and to every tool that brings in a source or
   makes a voice. No workspace stays chosen between calls. Folders exist only in the browser.

A Manager also uses `pandrator_get_workspace`, `pandrator_list_workspace_members`,
`pandrator_set_workspace_member_role`, `pandrator_remove_workspace_member`,
`pandrator_rename_workspace`, `pandrator_archive_workspace` and `pandrator_restore_workspace`.
`pandrator_leave_workspace` needs another Manager who stays. If a workspace has none left, an
Administrator finds it with `pandrator_list_workspaces_without_manager` and makes a Member its
Manager with `pandrator_recover_workspace_manager`. What somebody made belongs to the workspace and
stays when they leave.

## Bringing in a private project

`pandrator_preview_project_copy(project_id, destination_workspace_id)` shows what can go along;
`pandrator_copy_current_project` with its `expected_fingerprint` makes the copy and
`pandrator_get_project_copy` follows it. `project_id` comes from `pandrator_get_session`. The copy
is independent: the original stays private, keys are not copied, and later changes reach neither.

## Letting somebody only look

`pandrator_search_project_viewers` finds an account, `pandrator_grant_project_view` lets it read and
download one project, `pandrator_get_project_viewers` lists who may and
`pandrator_revoke_project_view` ends it. They find it with `pandrator_list_shared_projects`. To
edit, a person must belong to the workspace.

## Links for people without an account

An Administrator allows links with `pandrator_configure_public_sharing`;
`pandrator_get_public_sharing_settings` shows the state. It is off by default, and it does not put
Pandrator on the Internet. Do not switch it on to get something else to work.

`pandrator_create_project_link(project_id, label, mode, request_key)`: `manage_project` lets the
guest work in the project, with your services and at your cost; `review_translation` lets them
propose corrections to one translation (`target_artifact_id`). The address is shown once. Give it to
the person who asked for it and send it to nobody yourself. `pandrator_list_project_links` and
`pandrator_revoke_project_link` manage links.

Proposals come with `pandrator_list_link_submissions` and `pandrator_get_link_submission`. Read all
of them, then `pandrator_review_link_submission` accepts, which makes and chooses a new translation,
or rejects. The name of the guest is not checked. If `source_unavailable` is true, it cannot be
accepted.
