# Install Pandrator

The native Pandrator Manager is the recommended installation path. It includes
its own runtime, keeps runtimes and data in one explicit installation directory,
and lets you add, update,
repair, or remove local speech and transcription components without requiring
Docker, WSL, or a suitable system Python.

Pandrator starts in **Solo** mode. To use it with a team, finish installation,
set the initial Administrator password, then enable collaboration in Settings.
The same opt-in works later on an existing Solo installation; existing work stays
private. See [Solo, accounts and shared workspaces](../guides/collaboration.md).

The Manager's filesystem **workspace** is the installation location. Application
workspaces are separate personal/team ownership boundaries; project folders
organize content inside them.

## Choose the download

Open the [latest release](https://github.com/lukaszliniewicz/Pandrator/releases/latest).
Use its Windows or Linux download button, or choose a file from the table below.

| System | Asset pattern |
| --- | --- |
| Windows 10 or 11, 64-bit | `PandratorManager-…-windows-x86_64.exe` |
| Linux desktop, 64-bit | `PandratorManager-…-x86_64.AppImage` |
| Python 3.11 or 3.12, advanced use | `pandrator_manager-…-py3-none-any.whl` or `pipx install pandrator-manager` |
| MCP sidecar only | `pandrator_mcp-…-py3-none-any.whl` or `pipx install "pandrator-mcp[credential-stores,manager]"` |

Linux needs glibc 2.38 (Ubuntu 24.04, Debian 13, Fedora 39 or later); with an NVIDIA card Ubuntu 22.04 and Debian 12 also work. Reserve about 5 GB of free disk space for a first setup; a graphics card is optional.

Every release provides one `SHA256SUMS` file. On Linux, download it beside the
assets and verify a file with:

```bash
sha256sum --ignore-missing -c SHA256SUMS
```

On Windows, compare the release value with:

```powershell
Get-FileHash .\PandratorManager-*-windows-x86_64.exe -Algorithm SHA256
```

The Windows executable is not Authenticode-signed yet. When you open it, Windows
can show **Windows protected your PC** with only **Don't run** in sight: choose
**More info**, then **Run anyway**. The browser can also ask first whether to
**Keep** the file. Compare the checksum above before you do, and only use a file
from the official release page.

## Choose the installation location

The first interactive launch opens the operating system's folder chooser.
It says that a `Pandrator` folder will be created inside the folder you choose
and that about 4 to 5 GB of free space is needed. The Manager creates the
managed installation as:

```text
<selected parent>/Pandrator
```

For example, selecting `D:\Applications` creates
`D:\Applications\Pandrator`. Selecting `/srv` creates `/srv/Pandrator`.
If you choose an empty folder called `Pandrator`, or one that already holds
an installation, it is taken as the installation itself and its parent is
used as the workspace. Cancelling the chooser makes no installation changes.
Choose a directory writable by your account; `/srv` is an example for a server
where that access has already been arranged.

The launcher remembers the canonical location. Selection precedence is:

1. the `--workspace` command-line option;
2. `PANDRATOR_WORKSPACE`;
3. the workspace identified by an installed launcher; and
4. the remembered preference.

Use `--choose-workspace` to reopen the chooser. The same choice rule applies
to `--workspace` and `PANDRATOR_WORKSPACE`.

## Windows

Run the downloaded executable, choose the parent directory, and allow the
Manager to install Pandrator. The Manager opens its setup interface and then
the Pandrator browser interface. Under **Providers & services**, install only
the local engines you need.

Setup adds a **Pandrator** shortcut to the Start menu and lists Pandrator
under **Installed apps** for the current user. Opening the shortcut takes you
straight to Pandrator; if Pandrator is not installed yet, the Manager page
opens instead. Removing Pandrator from the Manager removes both entries.

The application, services, caches, and user data are placed inside the chosen
workspace, but user data is kept separate from replaceable runtime slots.
The Manager does not install operating-system packages. Calibre is optional
and needed to read DOCX and MOBI files; get it from calibre-ebook.com.

## Linux desktop

Make the AppImage executable and run it:

```bash
chmod +x PandratorManager-*-x86_64.AppImage
./PandratorManager-*-x86_64.AppImage
```

If AppImage mounting is unavailable:

```bash
APPIMAGE_EXTRACT_AND_RUN=1 ./PandratorManager-*-x86_64.AppImage
```

The same folder chooser and workspace rules apply as on Windows. Setup adds
a **Pandrator** entry to the application menu for the current user, with the
Pandrator icon. Opening it takes you straight to Pandrator; if Pandrator is
not installed yet, the Manager page opens instead. Uninstalling removes the
entry and its icon, and ends the connection of an assistant such as Claude
Desktop; remove Pandrator from the assistant's own settings afterwards.

Pandrator does not start when you log in unless you ask for it. A new
installation starts with it off; installations made by older versions keep
the login entry they already have. Choose **Start Pandrator when I log in**
in the first installation plan, or change it later under **Maintenance**.
Automatic start at login works on Linux with the user systemd service and on
Windows through the current user's Run key, including paths with spaces or
non-ASCII letters. The Manager updates an older login unit by itself when it
starts.

Where the desktop uses systemd, a Manager that the tray icon starts runs in a
scope of its own, `pandrator-manager-….scope`. Stopping or restarting the icon's
service then leaves Pandrator and its work alone. **Quit tray** in the icon's menu
does what it always did: with a systemd older than 250, as in Ubuntu 22.04, it
ends all of it, and with a later one all of it goes on. Logging out ends all of
it. If systemd opens no scope, the log of the icon says so, and the icon's service
and the Manager end together.

## Headless Linux

Pass the workspace explicitly and prevent browser launch:

```bash
./PandratorManager-*-x86_64.AppImage \
  setup --workspace /srv --no-open
```

The example creates `/srv/Pandrator`. A headless installation still needs
persistent Manager state and Pandrator data. Do not expose its loopback
listeners directly to the Internet. Follow the
[remote and headless guide](../operations/remote-and-headless.md) before
changing bind addresses or public origins.

## A useful first component set

You do not need every engine:

- **audio.cpp** with its **Kokoro** package is a lightweight first choice for
  ready-made voices. With a graphics card, **Qwen3 TTS CustomVoice** adds directed
  delivery.
- **Qwen3 TTS Base** or **XTTS v2** is a practical starting point for voice
  cloning. XTTS's model licence restricts use to non-commercial purposes.
- **CrispASR** supplies local transcription engines, timestamps, and optional
  diarization.
- Add an LLM or translation provider only when you want its language work.
- Add **RVC** only when you want speech-to-speech voice conversion.
- Add **Text recognition** when you have PDFs whose pages are pictures. It needs
  about 630 MB.

See [providers and voices](../guides/providers-and-voices.md) before choosing a
larger local model.

## Update an existing installation

Download and run the newer Manager for your operating system. It takes over from
an older one that is still running, while Pandrator keeps running. If the older
one is installing something, let it finish, then open the new one again. It
reuses the remembered workspace when possible; if asked, choose the same parent
directory as before. Opening an older download by mistake says so and hands
over to the installed Manager instead of replacing it. The Manager also
refuses a state database made by a newer Manager. Then open **Maintenance** in
the Manager: it says whether there is a newer Pandrator, and **Review update**
shows what would change.

Projects and generated media are not runtime slots and are preserved through
ordinary updates. Keep an independent backup of important projects before a
major update. More detail is in
[updates, data, repair, and removal](../operations/updates-data-and-repair.md).

## Python installations

Python packages are intended for advanced installations and automation:

```bash
python -m pip install "pandrator[automation]"
pipx install pandrator-manager
pipx install "pandrator-mcp[credential-stores,manager]"
```

A Python package installation does not enable autostart, launch a daemon,
install a component, or request elevation. The native Manager remains the
simplest complete installation.

The `automation` extra places the MCP runtime in the Pandrator environment so
a current Manager can supervise the local HTTP service. It does not expose a
remote listener; remote agent workstations still install the standalone MCP
command shown above.
