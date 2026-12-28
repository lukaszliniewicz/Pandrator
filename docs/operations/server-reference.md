# For the owner of a server

Where things are, how to get back in, and what listens where. How to give Pandrator an
address that others can reach is in
[remote and headless installations](remote-and-headless.md).

## Folders

With the Manager, everything is under one folder: `<parent folder>/Pandrator`.

| Folder or file | What is in it |
| --- | --- |
| `data/` | Your work: `pandrator.sqlite3`, `sessions`, `artifacts`, `voices`, `uploads`, `sounds`, `models` and the saved keys. This is [what to back up](updates-data-and-repair.md#backups) |
| `logs/services/` | One log for each program: `pandrator.api.log` (the pages and the API), `pandrator.worker.log` (transcription, translation, narration, export), `pandrator.mcp.log`, and one for each speech engine, such as `tts.audio_cpp.log`. An older part has `.1` at its end |
| `logs/manager.log` | What the Manager did |
| `app/versions/` | Installed versions of Pandrator, the newest and the one before |
| `services/`, `envs/` | Speech engines and their models |
| `state/` | The Manager's own database, settings and keys. Leave it alone |
| `cache/`, `downloads/` | Can be fetched again |

A log can hold file names and pieces of text. **Save a report for support** in the Manager,
under **Maintenance**, makes one file with the parts that help to find a fault.

Without the Manager, the data folder is the one named with `--data-dir` or
`PANDRATOR_DATA_DIR`, otherwise `~/.local/share/pandrator` on Linux (in
`XDG_DATA_HOME`, if that is set) and `%LOCALAPPDATA%\Pandrator` on Windows. The logs then go to the terminal, or to the journal
of the service that you make.

## Ports

Every program listens on `127.0.0.1` only, until you
[choose otherwise](remote-and-headless.md) for the first two.

| Port | Program |
| --- | --- |
| 8097 | Pandrator |
| 8098 | The Manager, once it has an address for other computers. Before that it takes a free port at each start, and its own launcher finds it |
| 8099 | MCP for assistants on this computer. Never forward it |
| 8060 | audio.cpp |
| 8000 to 8050, 8880 | Other speech engines, if installed |

## Start at boot

On Linux, the Manager starts with a systemd service of your own account:

```bash
pandrator-manager --workspace /srv autostart enable
sudo loginctl enable-linger "$USER"
```

The second line lets it run while nobody is logged in. With the AppImage, give
`--autostart` to `setup` instead of the first line. The Manager starts Pandrator and the
speech engines that were running before.

## The command line

`pandrator-manager` (from `pipx install pandrator-manager`) works on any installation, also
one made with a download: `--workspace` names its parent folder.

```bash
pandrator-manager --workspace /srv status
pandrator-manager --workspace /srv update --component pandrator --yes --wait
pandrator-manager --workspace /srv doctor
```

Pandrator itself has a command as well. The Manager keeps it in the installed version, in
`app/versions/<version>/.pixi/envs/default/`: `bin/pandrator` on Linux,
`Scripts\pandrator.exe` on Windows. Name the data folder each time:

```bash
cd /srv/Pandrator/app/versions/<version>
.pixi/envs/default/bin/pandrator --data-dir /srv/Pandrator/data session list
```

The next two sections write only `pandrator` for it. The data folder must be that of the
running installation: with another one the command answers just as well, but for another
library. `pandrator --help` lists what else it does.

## A forgotten password

**The Administrator's:**

- In the Manager, open **Maintenance**, then **Use Pandrator from another device**. Type a
  new **Owner password** twice and press **Save access settings**. This works on the
  computer itself or through HTTPS.
- Or on the command line, which asks for the new password:

  ```bash
  pandrator --data-dir /srv/Pandrator/data auth init --replace
  ```

Both sign this account out of every browser and end its API tokens, so its scripts need new
ones. Other accounts stay signed in; turn one off, or give it a new password, to end its
access.

**Somebody else's:** an Administrator makes a new password link in
**Settings**, under **Accounts and security**.

## A token for the API

Scripts sign in with a token:

```bash
pandrator --data-dir /srv/Pandrator/data auth token create \
  --label "nightly transcription" --expires-in-days 90 \
  --scope app.read --scope app.write --scope app.run --scope app.cancel
```

It is shown once. Send it as `Authorization: Bearer <token>`; the examples in
[quick transcription](../reference/quick-transcription.md#one-request-http-upload) expect it
in `PANDRATOR_TOKEN`. `app.read` alone lets a script look and change nothing.
`auth token list` and `auth token revoke` do what they say.

An assistant does not need this: it [asks for its own access](agent-connections.md).

## Without the Manager

Install the package (`python -m pip install pandrator`) and FFmpeg, then run two programs on
the same data folder: one serves the pages, the other does the work. Both keep running, so
each needs a terminal of its own.

```bash
pandrator --data-dir ~/pandrator-data auth init
pandrator --data-dir ~/pandrator-data serve --no-open-browser
```

```bash
pandrator --data-dir ~/pandrator-data worker
```

As systemd services, with an account `pandrator` and the package in
`/srv/pandrator/venv`, set the password as that account, so that the files are its own:

```bash
sudo install -d -o pandrator -g pandrator /srv/pandrator/data
sudo -u pandrator /srv/pandrator/venv/bin/pandrator --data-dir /srv/pandrator/data auth init
```

```ini
# /etc/systemd/system/pandrator-web.service
[Unit]
Description=Pandrator, pages and API
After=network-online.target

[Service]
User=pandrator
Environment=PANDRATOR_DATA_DIR=/srv/pandrator/data
ExecStart=/srv/pandrator/venv/bin/pandrator serve --no-open-browser
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

The second one, `pandrator-worker.service`, is the same with
`ExecStart=/srv/pandrator/venv/bin/pandrator worker`. Then:

```bash
sudo systemctl enable --now pandrator-web pandrator-worker
journalctl -u pandrator-worker -f
```

For an address that others can reach, `serve` needs `--public-url` and usually
`--proxy-hops 1`: see
[public hosting protection](public-hosting-protection.md#1-choose-a-hosting-setup).
Stop both services before you install a newer version, and save the data folder first.

## Environment variables

| Variable | What it does |
| --- | --- |
| `PANDRATOR_DATA_DIR` | The data folder, when you run `pandrator` without the Manager |
| `PANDRATOR_WORKSPACE` | The parent folder of the installation, for the Manager |
| `PANDRATOR_OWNER_PASSWORD` | The first password of the Administrator, read once at the first start of an installation that others can reach |
| `PANDRATOR_CA_BUNDLE` | A file with certificates (PEM) for downloads behind a company's proxy |
| `PANDRATOR_WORKER_COUNT` | With the Manager: how many jobs run beside each other. Without it, start a second worker service ([when it helps](troubleshooting.md#independent-jobs-wait-behind-a-long-generation)) |
| `PANDRATOR_SLOW_WRITE_MS` | From how many milliseconds a write to the database is named in the log as slow; 500 without it |

With the Manager, set them for the program that starts it: with systemd,
`systemctl --user edit` on its service.
