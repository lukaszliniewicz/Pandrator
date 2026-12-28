# Install Pandrator

You download one program, Pandrator Manager. It opens a page in your browser,
installs Pandrator and the models you choose, and keeps them up to date. You need
no Docker, no WSL and no Python of your own.

A first installation takes about five minutes on a fast connection: 1 to 2 GB to
download and about 5 GB on the disk. A graphics card is optional.

- [Windows](#windows)
- [Linux desktop](#linux-desktop)
- [A server without a screen](#a-server-without-a-screen)
- [Open, stop and remove Pandrator](#open-stop-and-remove-pandrator)
- [Update](#update)

## Windows

Windows 10 or 11, 64-bit.

1. Open the [latest release](https://github.com/lukaszliniewicz/Pandrator/releases/latest)
   and press **Download for Windows (.exe)**.
2. Start the file. Windows may show **Windows protected your PC**, because the
   program carries no paid signature: press **More info**, then **Run anyway**. You can
   [check the download](#check-the-download) first.
3. Choose where to install. A folder called `Pandrator` is made inside the folder you
   choose: `D:\Programs` gives `D:\Programs\Pandrator`.
4. The page opens in your browser and asks **What would you like to do?** Choose a card,
   for example **Narrate with ready-made voices**, or **Choose for myself** for the whole
   list.
5. Read the plan and press **Install selected items**. Nothing is downloaded before that.
   You can close the page while it works.
6. If you installed a voice, the page ends with a sentence spoken by it. Press
   **Open Pandrator**.

## Linux desktop

64-bit, with glibc 2.38: Ubuntu 24.04, Debian 13, Fedora 39 or later. With an NVIDIA
card, Ubuntu 22.04 and Debian 12 also work.

1. Open the [latest release](https://github.com/lukaszliniewicz/Pandrator/releases/latest)
   and press **Download for Linux (.AppImage)**.
2. Make the file executable: in the file manager under **Properties → Permissions**, or

   ```bash
   chmod +x PandratorManager-*-x86_64.AppImage
   ```

3. Start it with a double click, or

   ```bash
   ./PandratorManager-*-x86_64.AppImage
   ```

   If it says that FUSE is missing, start it this way:

   ```bash
   APPIMAGE_EXTRACT_AND_RUN=1 ./PandratorManager-*-x86_64.AppImage
   ```

4. Go on with step 3 of [Windows](#windows): choose a folder, a card, and press
   **Install selected items**.

## A server without a screen

The same AppImage works over SSH. Name the parent folder yourself; your account must be
able to write there:

```bash
./PandratorManager-*-x86_64.AppImage setup --workspace /srv --no-open
```

This makes `/srv/Pandrator` and prints an address that works once. On a first installation
it works only on the server itself; one that already has an address for other computers
keeps it. Show the printed address to nobody. To open it from your own computer, or to give Pandrator an address of its own,
follow [remote and headless installations](../operations/remote-and-headless.md). Do not
put the two pages on the Internet without it.

[For the owner of a server](../operations/server-reference.md) has the folders, logs,
ports, password recovery and start at boot on one page.

## Open, stop and remove Pandrator

- **Open it again** from the Start menu or the application menu: the installation adds
  **Pandrator** there. The icon in the tray opens it too, and stays while Pandrator is
  stopped.
- **Start with the computer** only if you want it: tick **Start Pandrator when I log in**
  in the plan, or later in the Manager under **Maintenance**. An installation made by an
  older version keeps the setting it has.
- **Stop it** from the tray icon, or in the Manager under **Install & launch → More → Stop
  Pandrator**. Without a tray, `pandrator-manager open --recovery` opens the Manager.
- **Remove it** in the Manager under **Maintenance → Uninstall Pandrator**, on Windows
  also from **Installed apps**. Your projects stay unless you choose to delete them.

## Update

The Manager shows a newer version under **Maintenance**. **Review this update** says what
would change; your projects and recordings are kept.

You can also download the newer Manager and start it. It takes over from the older one
while Pandrator keeps running. If the older one is installing something, let it finish
first. Opening an old download by mistake does no harm: it hands over to the installed one.

Save a copy of important projects before a large step. Which folder to copy is in
[updates, data, repair and removal](../operations/updates-data-and-repair.md#backups).

## Which models to begin with

You can add and remove models at any time. For a first try, one is enough:

- **Ready-made voices:** Kokoro is small and works on any computer. With a graphics card,
  Qwen3 TTS CustomVoice sounds better and takes directions such as "whisper".
- **Clone a voice:** Qwen3 TTS Base. XTTS v2 is an alternative, for non-commercial use only.
- **Transcribe:** Parakeet for 25 European languages, Whisper for all others.

The list in the Manager says for each model how well it suits your computer.
[Providers and voices](../guides/providers-and-voices.md) compares them, and also explains
how to use an online service instead of a model of your own.

## Check the download

Every release has a file `SHA256SUMS`. On Linux, put it beside the download:

```bash
sha256sum --ignore-missing -c SHA256SUMS
```

On Windows, compare the number in the file with this one:

```powershell
Get-FileHash .\PandratorManager-*-windows-x86_64.exe -Algorithm SHA256
```

The right number means that you have the file I published. Windows shows its warning anyway.

## Install with Python instead

For automation and for people who look after the environment themselves, with Python 3.11
or 3.12:

```bash
python -m pip install "pandrator[automation]"
pipx install pandrator-manager
pipx install "pandrator-mcp[credential-stores,manager]"
```

`pandrator` is the application alone: you start its server and its worker yourself
([how](../operations/server-reference.md#without-the-manager)). `pandrator-manager` is the
same Manager as in the downloads. `pandrator-mcp` connects an assistant on another computer
([connecting an assistant](../operations/agent-connections.md)). The packages start nothing
by themselves and add no entry to a menu.

## Working with other people

Pandrator begins as a program for one person, without a password. You can turn on accounts
and shared workspaces later in **Settings**; what you have made stays yours. See
[Solo, accounts and shared workspaces](../guides/collaboration.md).

## Where the Manager installs

The folder chooser wants the parent folder. If you choose an empty folder called
`Pandrator`, or one that already holds an installation, that folder itself is taken. The
Manager remembers the place. If several are known, it takes the first of these:

1. `--workspace <parent folder>` on the command line;
2. the environment variable `PANDRATOR_WORKSPACE`;
3. the installation that an installed launcher belongs to;
4. the place it remembers.

`--choose-workspace` opens the chooser again.
