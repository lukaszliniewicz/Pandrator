# Connect an agent to Pandrator

On the computer where Pandrator is installed, open **Settings**, **AI
assistants**, and copy the line for your program. Claude Code, Codex and
OpenCode take one line in a terminal; Claude Desktop, Cursor, VS Code and
Antigravity take an entry in a file of yours. The page shows which assistants
have called and when. No key is shown or stored: the entry starts a small
bridge that finds the installed Pandrator when it runs, so it survives updates.

The same line or entry comes from a terminal:

```console
pandrator-manager --workspace /path/to/parent mcp-config claude-code
pandrator-manager --workspace /path/to/parent mcp-config codex
```

Use `opencode`, `antigravity`, `claude-desktop`, `cursor` or `vscode` in the
same way. The workspace is the parent folder selected in the launcher, not its
inner `Pandrator` directory. Start Pandrator once first; the bridge needs the
Python environment that the first start creates. OpenCode reads every tool
before the first word, so its entry loads only those for the work itself
(`PANDRATOR_MCP_TOOLSETS=work`); the OpenCode line needs OpenCode 2 or newer.

| Situation | Connection |
| --- | --- |
| Agent on the same computer | The line above |
| Program that can only use an HTTP address | The managed service, with its key |
| Agent on another computer | Stdio beside the agent, to a fixed address |

## Teams and named accounts

Use a separate stdio sidecar and browser PKCE application enrollment for each
teammate, even when they use the same Pandrator server. Sign in as the intended
person, approve only their needed workspaces/projects, and request the complete
scope set. Creating or joining a workspace needs `app.read`, `app.write` and
`app.workspaces.enroll`. Editing existing approved content does not require the
create/join scope. Re-enroll to seek additional approval; old tokens do not grow
new scopes automatically.

The shared installation's managed HTTP bearer represents its local Owner/service
boundary. Do not distribute it to teammates or use it as a named-account login.
Instance Administrator and workspace Manager are different roles. Read the
[collaboration setup guide](../guides/collaboration.md) and the
[MCP collaboration workflow](../../pandrator_mcp/guides/collaboration.md) before
configuring team access.

## Managed HTTP on the same computer

An application bundle with Pandrator's automation extra also registers the
optional `pandrator.mcp` service. The Manager starts it after the application
and worker, monitors `GET /health`, and reports its state in
`GET /v1/application` and `GET /v1/services`. An MCP failure is visible there
and in the service log, but does not prevent the browser application from
starting.

The service listens only on `127.0.0.1:8099`, at `http://127.0.0.1:8099/mcp`.
Every protocol request requires the separate bearer stored at
`<workspace>/Pandrator/state/mcp.secret`. The Manager creates that file with
owner-only protection. It is not the Manager client credential or an
application token, and it must not be placed in a prompt, repository, project
configuration, or MCP tool argument.

For a program that needs the address, add `--include-credential` to
`mcp-config`. The output then contains the bearer: merge it into the program's
private user configuration, keep that file owner-readable, and do not paste it
into chat or commit it. If `mcp-paths` says the target is not initialised while
Pandrator is running, start the service with
`pandrator-manager --workspace /path/to/parent runtime-start pandrator.mcp`.

## Files the assistant may use

Both connections use a non-secret target named `managed-local` in
`<workspace>/Pandrator/state/mcp-targets.json`. New installations expose the
current user's home directory as source root `home` and use
`<workspace>/exports` as the output root. Change these in the application's
Settings or through the Manager:

```console
pandrator-manager --workspace /path/to/parent mcp-paths source-add \
  downloads /home/me/Downloads
pandrator-manager --workspace /path/to/parent mcp-paths output-set \
  /home/me/Pandrator-outputs
pandrator-manager --workspace /path/to/parent mcp-paths list
```

On Windows, use absolute Windows paths and the corresponding workspace path.
The model sees only the approved root names and relative entries. Hidden files
and folders, such as `.ssh` or `AppData`, are neither listed nor imported; to
use one, approve that folder itself. Changes apply to the next
browse/import/download operation without a restart.

## Stdio and remote targets

Stdio starts one MCP process for one named target. Its generated host fragment
contains an executable, target name, and non-secret configuration path; the
application and optional recovery credentials stay in their configured local
credential stores.

```console
pandrator-mcp host-config codex --target production
pandrator-mcp host-config opencode --target production
```

For a remote Pandrator installation, run this process on the agent workstation.
That placement lets the agent import from directories explicitly approved on
its own machine while Pandrator remains behind one authenticated HTTPS API.
Do not publish the loopback managed HTTP listener through a reverse proxy. A
future remote HTTP mode requires its own audience-bound OAuth contract; an
application token is deliberately not accepted as an MCP bearer.

## Protocol and security behavior

The managed HTTP endpoint uses the final MCP 2026-07-28 stateless request
model. It validates `Host` and `Origin`, limits request bodies, rejects duplicate
or invalid authorization headers, and binds to a loopback IP rather than a
wildcard interface. Stdio keeps protocol frames on stdout and redirects
dependency diagnostics to stderr.

Both transports expose the same tools, resources, prompts, typed failures, and
Pandrator plans. Changing transport does not expand the agent's application or
Manager authority.

For exact target enrollment, scope recipes, host fragments, and diagnostics,
continue with the [Pandrator MCP guide](../../pandrator_mcp/README.md). For
networked installations, see [remote and headless operation](remote-and-headless.md)
and [privacy and security](../security/privacy-and-security.md).
