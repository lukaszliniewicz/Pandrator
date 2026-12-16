[![Download for Windows (.exe)](https://img.shields.io/badge/Download_for_Windows-.exe-2563eb?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.18.3/PandratorManager-0.9.34-windows-x86_64.exe) [![Download for Linux (.AppImage)](https://img.shields.io/badge/Download_for_Linux-.AppImage-168572?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.18.3/PandratorManager-0.9.34-x86_64.AppImage)

# Pandrator 0.18.3

**In collaboration mode, connection settings now need a workspace manager.**

- **Who it affects.** Teams using collaboration mode. Only a workspace manager holding `app.credentials.write`, by sign-in or token, can set connections, endpoints and credential references, in a project's settings or inline with a run. Members still select existing connections, providers, models and voices and edit everything else. On a single-owner installation nothing changes.
- **Refusals name the field.** The answer is 403 `scope_denied` with the field paths, and `required: workspace_manager` when the role is what is missing. A token without `app.credentials.write` that selects a speech connection in a project's speech settings now gets this 403 as well, instead of 422.
- **Inherited connections stay inherited.** When someone who may not set connections saves a project's settings, a connection the project only inherits from its workspace is not stored with them, so a later change to the workspace's connection still reaches the project.
- **Updating.** No database changes; 0.18.2 can open the library again if you go back. The Manager and MCP are unchanged.

**What this fixes.** In collaboration mode, 0.18.2 let any sign-in or token holding `app.credentials.write` set connection fields, but it did not check the workspace role. A member's own sign-in carries that scope, so a member could set connections, endpoints and credential references in a project's settings or inline with a run, and Pandrator then used them with the workspace's stored credentials. Single-owner installations were not affected. If you run collaboration mode, update, then review the connection settings in your projects: Pandrator keeps using values stored before the update.

[Detailed changes](https://github.com/lukaszliniewicz/Pandrator/blob/v.0.18.3/docs/release-changes-0.18.3.md).

Includes **Pandrator 0.18.3**, **MCP 0.9.3**, and **Manager 0.9.34**. Use the Windows or Linux Manager download to install or update; the Windows launcher is unsigned. `SHA256SUMS` covers release assets. GitHub's source archives are intended for developers.
