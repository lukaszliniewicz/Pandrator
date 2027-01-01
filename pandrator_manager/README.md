# Pandrator Manager

Pandrator Manager installs and updates Pandrator, manages local engines, and
helps recover a damaged installation. It runs independently of the application
and opens its setup and recovery screens in your browser. A tray icon provides
quick access on desktop systems.

By default, its authenticated API is reachable only from the same computer.
Explicit network and HTTPS settings support headless servers and GPU pods.

For most users, the easiest installation is the Windows executable or Linux
AppImage on the
[latest Pandrator release](https://github.com/lukaszliniewicz/Pandrator/releases/latest).
These packages include their own runtime and do not require a suitable system
Python. The public [installation guide](https://github.com/lukaszliniewicz/Pandrator/blob/main/docs/getting-started/installation.md)
explains download selection, checksums, and workspace choice; this component
guide covers Manager commands and operational details.

## Safety and ownership

- One Manager instance controls one explicit workspace.
- Install, update, repair, removal, and runtime changes show an exact plan
  before they run.
- The Manager checks disk space, paths, ports, downloads, and other
  prerequisites before changing the installation.
- Components are staged and validated before becoming active. A failed
  activation returns to the previous working slot.
- The Manager stops only processes it can identify and removes only paths it
  owns.
- User data is separate from replaceable runtimes and is preserved by default.
- The optional tray is only a client. Closing it does not stop the Manager,
  Pandrator, or a running service.
- Manager updates are checked against project-signed manifests and artifact
  hashes.

The Windows executable is not Authenticode-signed and may produce an
**Unknown publisher** or SmartScreen warning. Verify it against the release's
single `SHA256SUMS` file when you download it.

## Installation

The native packages on the
[latest release](https://github.com/lukaszliniewicz/Pandrator/releases/latest)
are the recommended installation:

- Windows: `PandratorManager-…-windows-x86_64.exe`
- Linux: `PandratorManager-…-x86_64.AppImage`

If you already have Python 3.11 or 3.12, install the Manager as an isolated
command-line tool:

```bash
pipx install pandrator-manager
# or
uv tool install pandrator-manager
```

The tray dependencies are included so native and Python installations can use
the desktop tray without a separate extra. For a downloaded wheel, replace the
package name with its local path.

For development from this checkout:

```bash
python -m pip install -e ./pandrator_manager
```

A normal Python package installation does not enable autostart, launch a
daemon, download a component, or request elevation.

### Installation location

On its first interactive desktop launch, the native Windows or Linux launcher
opens the operating system's folder chooser. Select the **parent directory**;
the managed installation is created as `<selected directory>/Pandrator`.
Cancelling the chooser makes no installation changes.

The launcher stores the canonical parent directory in the user's platform
configuration directory and reuses it on later launcher, CLI, and optional
tray runs. The installed stable launcher also identifies its own workspace,
while autostart, manager handoff, and every component operation carry that
workspace explicitly. This prevents a later component installation from
silently returning to the home directory.

Use `--choose-workspace` to reopen the chooser, or select a location
non-interactively:

```bash
PandratorManager-x86_64.AppImage setup --workspace /path/to/parent
PandratorManager-windows-x86_64.exe setup --workspace D:\path\to\parent
```

`--workspace` takes precedence over `PANDRATOR_WORKSPACE`, which takes
precedence over launcher discovery and the remembered preference. Headless
deployments should pass one of those explicit values; `--no-open` never opens
a native dialog. The launcher can also reuse the workspace preference written
by older Pandrator installers.

## Basic use

```bash
pandrator-manager --workspace /path/to/parent start-manager
pandrator-manager --workspace /path/to/parent status
pandrator-manager --workspace /path/to/parent list
pandrator-manager --workspace /path/to/parent open --recovery
```

The mutation grammar is plan first, then execute the same action only when the
component reports it as supported:

```bash
pandrator-manager --workspace /path/to/parent plan \
  --kind ACTION --component ID[:COMPUTE[:QUANTIZATION]]
pandrator-manager --workspace /path/to/parent ACTION \
  --component ID[:COMPUTE[:QUANTIZATION]] --yes --wait
```

The first command is read-only. `install`, `update`, `repair`, `remove` and
`uninstall` without `--yes` print a short summary (what changes, models with
sizes, folder, free space, warnings) and change nothing; with `--json` they
print the whole plan. With `--wait`, what the Manager is doing is printed to
standard error as it changes.

An installation is refused when the disk has less free space than the plan
needs. Downloading a model is tried three times when the connection drops and
given up after ten minutes without new data. If an installation fails, the
models that had arrived are kept in `Pandrator/downloads` and used by the next
attempt; they are removed once installed, or after 14 days.

For speech models, `models` lists what can be
installed, with the download size, languages and licence class:

```bash
pandrator-manager models --language pl
pandrator-manager --workspace /path/to/parent install \
  --model qwen3_tts_1_7b_base_q8_0 --yes --wait
pandrator-manager --workspace /path/to/parent update \
  --add-model kitten_tts2_q8_0 --yes --wait
```

`--model` gives the exact list of models to have (repeat it), and
`--add-model` adds to the installed ones; use one or the other. Both select
`audio_cpp` if no `--component` names it, so the first installation on a new
computer needs `--component audio_cpp:cuda` only to choose the graphics
backend. `models --installed` shows what is there now.

The action is available only when the
Manager's component definition has a supported recipe; see
[Current component coverage](#current-component-coverage).

### Connect a local agent

On the computer of the installation, **Settings**, **AI assistants** shows a
line or an entry for each program. The same comes from a terminal:

```bash
pandrator-manager --workspace /path/to/parent mcp-config claude-code
```

Use `codex`, `opencode`, `antigravity`, `claude-desktop`, `cursor`, or `vscode`
in the same way. It holds no key: it starts `pandrator-manager mcp-stdio`, which
finds the installed application when it runs and keeps working after updates.
A program that needs the address of the authenticated MCP service which the
Manager supervises takes `--include-credential`; that output contains a secret,
so never paste it into a prompt or commit it. The guide
[Connect an assistant to a remote Pandrator](https://github.com/lukaszliniewicz/Pandrator/blob/main/docs/operations/agent-connections.md)
shows which file to add each entry to and how to finish the setup in the
program.

Approve local input and output directories without locating the application's
private Python environment:

```bash
pandrator-manager --workspace /path/to/parent mcp-paths source-add downloads /home/me/Downloads
pandrator-manager --workspace /path/to/parent mcp-paths output-set /home/me/Pandrator-outputs
pandrator-manager --workspace /path/to/parent mcp-paths list
```

Start Pandrator once before configuring paths, and start its assistant service
if it is not running (`runtime-start pandrator.mcp`). The full transport and host
guide is [Connect an agent to Pandrator](https://github.com/lukaszliniewicz/Pandrator/blob/main/docs/operations/agent-connections.md).

Runtime and recovery examples:

```bash
pandrator-manager --workspace /path/to/parent runtime-start tts.xtts
pandrator-manager --workspace /path/to/parent runtime-restart pandrator
pandrator-manager --workspace /path/to/parent operations --active
pandrator-manager --workspace /path/to/parent cancel OPERATION_ID
pandrator-manager --workspace /path/to/parent doctor
pandrator-manager --workspace /path/to/parent autostart enable
```

`runtime-start`, `runtime-stop` and `runtime-restart` take service IDs or a
component's name such as `pandrator` or `audio_cpp`, which means all of its
services. An unknown name is answered with the valid ones. Before Pandrator is
stopped or restarted, a narration pauses at the end of its present passage. If
other work would be broken off, the command asks first; a script is not asked.

Use `--json` for automation. The manager API and operation records are
versioned; clients should use stable component and service IDs rather than
persisting transient loopback ports.

When the active Pandrator application bundle includes its automation extra,
the Manager also registers optional service `pandrator.mcp`. It binds to
loopback, depends on the application API, and is started and stopped with the
application. Its failure is reported without preventing the core browser and
worker services from running. Exact agent-host configuration belongs to the
[Pandrator MCP guide](https://github.com/lukaszliniewicz/Pandrator/blob/main/pandrator_mcp/README.md).

## Headless and remote deployment

The native launcher can prepare exact workstation-facing URLs for both
setup/recovery and Pandrator:

```bash
pandrator-manager-launcher setup \
  --workspace /srv \
  --remote-setup-url https://setup.example.test \
  --remote-pandrator-url https://pandrator.example.test \
  --trusted-proxy-hops 1 \
  --no-open
```

The command still prints a short-lived, one-use recovery URL when
`--no-open` is used. HTTPS mode expects an operated reverse proxy or ingress
and binds to `127.0.0.1` by default. For a pod ingress in another network
namespace, add `--network-bind-host 0.0.0.0` and restrict access with the
platform's network policy.

The URL token is only a bootstrap credential. After exchange, the browser
receives a revocable, HTTP-only authorization that survives manager restarts
and ordinary updates; only its SHA-256 digest is stored in manager state.
Loopback and HTTPS authorizations use a 30-day inactivity window and a 90-day
absolute limit. Trusted private HTTP offers a remembered-browser choice with a
7-day inactivity window and 30-day absolute limit, or a browser-session-only
authorization. Reloading the page renews CSRF state without requiring another
launch URL. The recovery header can sign out the current browser or forget all
authorized browsers.

For a trusted LAN or VPN without TLS, use exact
`http://server:port` URLs and `--allow-insecure-private-network`. The public
and listening ports must match, forwarded headers are not trusted, and an
owner password must be initialized locally because the manager will not
accept password submission over remote plain HTTP. `PANDRATOR_OWNER_PASSWORD`
is supported as a one-time deployment secret for first startup; it is
consumed from the environment and is not persisted or forwarded to backend
workers.

The remote setup manager controls only its own host and workspace; it is not a
multi-host controller. The normal Pandrator WebUI keeps host mutations local
by default. A trusted deployment operator may explicitly set
`PANDRATOR_ALLOW_REMOTE_MANAGER_MUTATIONS=1`; application calls still require a
current instance Administrator and the relevant Manager scopes. A workspace
Manager role alone does not authorize host changes. The recovery UI remains
the recommended remote installation and repair surface.

### MCP recovery enrollment

Pandrator MCP normally reaches Manager through the authenticated application
proxy. This keeps the permanent Manager client bearer on the managed host.

An operator who needs app-down remote diagnostics or recovery may expose the
Manager's separately bounded HTTPS recovery origin and enroll a distinct MCP
credential:

```bash
pandrator-mcp target add production \
  --mode external \
  --origin https://pandrator.example \
  --recovery-origin https://recovery.pandrator.example \
  --scope app.read \
  --scope manager.read \
  --recovery-scope manager.read \
  --recovery-scope manager.runtime

pandrator-mcp target login production
pandrator-mcp target pin production
pandrator-mcp target login production --manager-recovery
pandrator-mcp doctor --target production
```

Open the one-use Manager recovery URL first so the enrollment approval opens
in an authorized browser. The approval page shows the client, both canonical
origins, what the client will be able to do, and for how long. The issued recovery credential is
audience- and instance-bound, expires after at most 30 days, is rate-limited
per client, and is stored directly in the workstation's OS keyring.

Direct automation is disabled unless Manager is configured with an exact
HTTPS recovery origin. It cannot use the permanent local bearer, change
network settings, access arbitrary files, or bypass native plans and
confirmations. It cannot uninstall Pandrator either, not even with a plan that
you made yourself. Application and recovery clients can be revoked independently
through their owner-authorized client-administration APIs.

The local workspace owner can inspect and revoke recovery clients without
copying the permanent Manager bearer out of the host:

```bash
pandrator-manager --workspace /srv automation-client list
pandrator-manager --workspace /srv automation-client revoke CLIENT_ID --yes
```

The recovery browser offers the same owner operation. After server-side
revocation, delete the controller's separate keyring value with
`pandrator-mcp target logout production --manager-recovery --yes`.

For a pod, persist both the Pandrator data root and the Manager workspace/state
and restrict a cross-namespace `--network-bind-host 0.0.0.0` listener with
platform network policy. Losing either state volume changes the identity that
the MCP pins and requires deliberate re-enrollment.

The complete workstation, LAN, external-server, pod, and agent-host setup is in
the
[Pandrator MCP guide](https://github.com/lukaszliniewicz/Pandrator/blob/main/pandrator_mcp/README.md).

## Legacy import, releases, and uninstall

Inspect legacy state without changing it:

```bash
pandrator-manager --workspace /path/to/parent legacy
pandrator-manager --workspace /path/to/parent legacy-import --yes
```

The first command only inspects the older installation. Import keeps unknown
files in place, can be repeated safely, and refuses to proceed if the inspected
source changes before confirmation. Use `--json` for automation.

Inspect accepted Manager release slots or review a signed Manager release:

```bash
pandrator-manager --workspace /path/to/parent releases
pandrator-manager --workspace /path/to/parent release-plan \
  --manifest /path/to/release-manifest.json
pandrator-manager --workspace /path/to/parent release-update \
  --manifest /path/to/release-manifest.json --yes --wait
```

These commands verify the embedded trust policy, platform/architecture,
artifact length and SHA-256, release sequence, compatible manager version,
and signing-key rotation. Callers cannot replace the project's trusted key
with an arbitrary one. A release manifest for another product is refused;
Pandrator itself is updated as a component.

Uninstall first emits a reviewable plan:

```bash
pandrator-manager --workspace /path/to/parent uninstall
pandrator-manager --workspace /path/to/parent uninstall \
  --preserve-data --yes --wait
pandrator-manager --workspace /path/to/parent uninstall \
  --export-data /new/path/pandrator-data.zip --preserve-data --yes --wait
pandrator-manager --workspace /path/to/parent uninstall \
  --purge-data --yes --wait
```

A plan that deletes user data says how many projects and how many bytes it
deletes. Preservation is the default. Export refuses to overwrite an existing
destination and verifies the ZIP before removal. Purge has a distinct
destructive confirmation. The launcher performs final cleanup after the
Manager exits and removes only files owned by the selected installation.

## Surfaces

Beside `/v1/status`, `GET /v1/computer` says what the computer has (graphics
cards and their memory, processor, memory, free space) with the figures the
model measurements were made on, and `GET /v1/updates` says whether a newer
Pandrator, Manager or local component is available. Updates are looked for only
when asked, the answer is kept for twelve hours and `?refresh=1` asks again.
"Open Pandrator" in the tray starts Pandrator first when it is installed and
stopped.

- The Pandrator WebUI shows provider installation and runtime actions where
  they are relevant.
- The manager recovery WebUI works before Pandrator is installed and while it
  is stopped or unhealthy.
- The CLI provides recovery and automation parity.
- `pandrator-tray` provides convenience actions only and is never required.

The tray extra is never a daemon dependency. `pandrator-tray --check` reports
whether a usable desktop backend exists; on headless Linux it returns
`unavailable: No graphical desktop session is available.` without importing
an X11 backend or creating the requested workspace. Quitting or losing the
tray does not stop any managed process.

## Current component coverage

The Manager installs, updates, starts, stops, repairs, and removes the current
component catalogue. A first installation finishes without an optional
component that fails: the page names it and the reason, and it can be tried
again later. Every other change is undone as a whole when a part of it fails.

- audio.cpp, Pandrator's default speech provider, supports CPU, CUDA or Vulkan
  on Linux x86-64 and Windows x86-64. It carries the packaged voice models and
  is installed and updated by the Manager.
- Kokoro supports CPU, CUDA, ROCm on supported modern AMD hardware, and Metal.
  On Windows its Japanese part comes ready-made, so no C++ compiler is needed.
- VoxCPM is made for CUDA; it also runs on the processor, slowly.
- CrispASR offers Whisper, Parakeet, and MOSS choices; MOSS diarization with Q8
  precision is the default.
- Qwen3 TTS defaults to the 1.7B model. Automatic hardware selection sends
  unsupported or older AMD hardware to the CPU path.
- Text recognition reads scanned PDFs on the processor of Linux x86-64 and
  Windows x86-64. Its packages are pinned in
  `pandrator_manager/text_recognition/pixi.lock` and its models in `models.json`
  beside it, both with SHA-256. Installing fetches all of them, so reading a book
  needs no network.
- XTTS inference is available, but XTTS fine-tuning is not currently offered
  by the Manager.

Pandrator and source-backed engines are downloaded into staging, checked, and
activated side by side. Manager updates use the project-signed release
channel.

For **audio.cpp Kokoro**, the **Kokoro Japanese support** install setting is
optional and defaults to **Not installed (smaller download)**. **Add Japanese
support** installs private native MeCab and the pinned UniDic pronunciation
dictionary, then prepares a separate GGUF with unchanged tensor bytes and
precision. It adds about 502 MiB to the download; allow 3 GiB extra disk space
for one precision, including cache and temporary files. The same setting works
when updating an existing Kokoro installation. No Python binding or system
MeCab configuration is required. See
[Japanese with Kokoro](../docs/guides/providers-and-voices.md#japanese-with-kokoro).

## Shared model browser

The standalone Manager groups audio.cpp packages with the same helpers as the
main application: families, Qwen model sizes and voice variants, Pocket languages,
and individual quantizations. Recommendation reasons come from the shared curated
catalogue. The default filter retains recommended, selected and installed
packages; searching and filtering never change the installation selection.

`recovery_ui/static/model-groups.js` is a committed browser bundle generated from
`web/src/lib/local-model-groups.ts`. After editing the shared helpers, run
`npm --prefix web run build:manager-models`. CI checks bundle freshness with
`npm --prefix web run check:manager-models`; frozen Manager packages include the
bundle and do not need Node.js at runtime.

Model capability filters use `audio_cpp_model_metadata.json`, generated by
`python scripts/generate_audio_cpp_model_metadata.py` from the application's
canonical catalogue. Run the same command with `--check` to detect drift. The
standalone package includes this projection and has no runtime dependency on
the application. Family grouping changes presentation only; installation always
uses the original package IDs. Chatterbox and FireRed variants share umbrella
families while retaining their individual capabilities.

## Getting help

Use [GitHub Issues](https://github.com/lukaszliniewicz/Pandrator/issues) for
problems or suggestions. After a failure, use **Save a report for support** in the
Manager WebUI and attach the ZIP with the action you attempted. The bundle
excludes Manager databases, sessions, credential files, and raw environment
variables; it also redacts known sensitive fields and local paths. Review it
before sharing.

## License

Pandrator Manager is released under the
[MIT License](https://github.com/lukaszliniewicz/Pandrator/blob/main/LICENSE).
Third-party runtimes, services, and models retain their own licences and usage
conditions.
