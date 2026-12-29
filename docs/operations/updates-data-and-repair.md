# Updates, data, repair, and removal

Pandrator Manager treats application and service runtimes as replaceable,
versioned components. Projects, generated media, configuration, and Manager
state live outside those runtime slots. This separation makes an update or
repair safer, but it is not a substitute for a backup.

## Know the workspace

One Manager instance owns one explicit workspace. Native launchers accept the
parent directory and create the workspace as `<selected parent>/Pandrator`.
`--workspace` is that parent directory, not the inner `Pandrator` folder;
command-line operations should pass the same parent deliberately. Avoid
copying individual runtime directories between workspaces or editing
active-slot metadata by hand.

The workspace contains application and component runtimes, caches, Manager
state, and the configured Pandrator data location. Data and replaceable
runtimes have different ownership and uninstall behavior.

## Updating

The **Maintenance** page of the Manager says which version of Pandrator and of
the Manager is installed and whether there is a newer one. **Review update**
shows what an update would change, download and stop before anything happens.
Each speech engine has its own **Update**; in Pandrator, **Providers → Local**
offers one plan for all that have something newer.

The Manager can also be updated by downloading the newer one and starting it:
it takes over from the one that runs. If an update of the Manager fails or is
interrupted, the previous Manager starts again and says so.

Components are downloaded to staging, checked, and activated side by side. A
failed activation should leave the previous working slot available. Do not
manually delete the old slot while an operation is active.

For a native installation, downloading and running a newer Manager executable
or AppImage updates the entry point. It should discover the remembered
workspace; if prompted, select the same parent directory as before.

## The first start after an upgrade

When a new version changes how the library is stored, as 0.16 does, its first
start upgrades the database before the app opens. It first checks for free
space and copies the databases and settings to
`backups/pre-web-<date and time>` in the data folder, then upgrades in a
single step: if the process is stopped or the machine loses power part way,
the library is left as it was, and the next start begins again with a new
backup. After a successful upgrade the two newest copies are kept and older
ones are removed; a folder you renamed is never removed. On a large library
this takes minutes, up to a quarter of an hour; the last of them check every
reference in the database, and the progress page says so.

If a library was upgraded by a newer Pandrator, an older version stops before
copying anything and says so. Install the newest version, or restore the copy
made before that upgrade, which the message names when one is there.

Pandrator answers meanwhile. The browser shows a progress page naming the step
(backing up, upgrading, step 3 of 5, starting) and opens the app by
itself when it is ready; a tab of the app left open moves to that page and
back. **Open** in Manager shows the same page and signs you in once the app
opens. Leave Pandrator and Manager running while it is shown. If the upgrade
fails, the page stays up with the reason (on the computer running Pandrator,
also where the log and the backup are), and the library is as it was before
the upgrade started. An update started in the Manager whose library upgrade
fails is put back, and the previous version starts again on that library.
Background work started meanwhile waits for the upgrade to finish.

For scripts and agents, `GET /api/v1/health` answers 200 with `ready: false`
and a `startup` object (phase, step and step count) while the server prepares,
and `ready: true` once the app serves. Every other API route answers 503 with
the code `starting` until then.

## Jobs survive the browser

Closing a browser tab does not stop transcription, generation, assembly,
installation, or another durable operation. Reopen Pandrator or Manager and
inspect the active work. Starting the same expensive action again can create a
second job rather than “wake up” the first one.

Use cancellation only when the operation reports it is cancellable. A process
or service can require a short cleanup phase after cancellation.

Stopping Manager waits for work it is currently executing, including operation
cleanup, before releasing the workspace. Request cancellation first if you want
to stop an operation that supports it.

## Check the installation and the library

Under **Maintenance → Checks, import and uninstall** the Manager's page has three
separate steps:

- **Check the installation** looks at the programs, the ports, the free space
  and the version of the library. It takes seconds.
- **Check the library** reads the whole database and says whether it is damaged.
  A library of several gigabytes takes minutes on a slow disk; you can go on
  working and close the page. The page keeps the date and the result of the last
  check.
- **Save a report for support** makes a ZIP file with the logs, the state of the
  programs and the last failed jobs. It leaves out keys and passwords; read it
  before you send it to somebody.

## Repair before reinstalling

Repair is appropriate when a managed runtime is incomplete, its environment is
damaged, a service fails readiness checks, or an activation was interrupted.

Installing and updating take the newest released version. Repair fetches the
version that is installed, also when it came from a commit between two releases,
so your projects never meet an older version than the one that last opened them.

Review the repair plan: it should replace owned runtime material while
preserving user data. If repair repeatedly fails, save a report for support
before removing anything.

For exact CLI plans, operation records, service control, and recovery access,
use the [Manager guide](../../pandrator_manager/README.md).

## Import from the old desktop version

**Look for an older installation**, on the same page, finds what a Pandrator
from before the Manager installed and shows what it would take over. It copies
voices, settings and trained XTTS models into the data folder; the old files
stay where they are. If the new installation has a library already, the page
says that the older projects are not in it and where the old library was put.

## Backups

Keep an independent backup of important projects before a major update,
storage migration, or uninstall. The Manager cannot go back to an older
version of Pandrator, and a newer database does not open in an older
Pandrator. If a new version has a fault, use a corrected release rather than
trying to downgrade the installation.

To save a library by hand:

1. Stop Pandrator, the Manager and any local speech or transcription engines.
   Let running work finish or cancel it cleanly first. Do not copy a library
   while a service is writing to it.
2. Copy the whole data folder to another folder or disk. It contains
   `pandrator.sqlite3` together with its `-wal` and `-shm` files, `sessions`,
   `artifacts`, `voices`, `uploads`, `sounds`, `models` and `secrets.json`.
   The copy holds the API keys that Pandrator keeps in this folder, so save it
   where only you can read it, and keep the permissions of the files (on Linux:
   `cp -a`). Keys in the system's credential store, in secret files elsewhere or
   in environment variables are not in it: note which connections use them.
   Keep the copy together: copying the database without its `-wal` file loses
   recent changes, and a `-wal` file left beside a restored database is
   replayed by SQLite and can damage it.
3. To put a library back, stop Pandrator and the Manager, move the current data
   folder aside, copy the whole saved folder back into its place, and start
   Pandrator again. Open a project, play a take, and test a connection that uses
   a saved key before removing the folder you moved aside. On Linux, Pandrator
   refuses a `secrets.json` that other users can read; `chmod 600 secrets.json`
   corrects that. A saved library also brings back accounts, API tokens and
   links that you removed after you saved it: revoke them again before others
   can reach Pandrator.

The copies that Pandrator makes in `backups/` (such as
`backups/pre-web-<date and time>`) hold the database and settings made during
an upgrade, without media, uploads, voices or exports. The two newest are kept
after an upgrade. They are for recovering an upgrade and are not a complete
library backup. To go back to an earlier version, put back the copy that was
made before the upgrade to the newer one; what was done since then is not in
it.

## Uninstall choices

Removal is done by the launcher, the program you downloaded. An update made
inside the Manager renews it only when nothing runs from it, so download and run
the newest Manager once before you remove an installation.

Manager removal is plan-first. User data is preserved by default. Exporting
data, preserving it in place, and purging it are deliberately distinct
choices; purge requires its own destructive confirmation. An export refuses to
overwrite an existing destination and is verified before removal continues.

Read the proposed paths. The Manager should remove only files owned by the
selected installation. If the reported workspace or data root is not the one
you expect, stop rather than “trying it to see what happens”—a philosophical
method best reserved for soup, not storage.

Close Explorer windows and other programs that have the folder open first. On
Windows a folder in use cannot be moved; the Manager waits up to twenty seconds
for it, then puts everything back and starts again.

If you ended the Manager in Task Manager, its engines still run, as
`python.exe`, `pixi-….exe` or `audiocpp_server.exe` from inside the installation
folder, and hold that folder. Start the Manager again and uninstall from there.

Uninstalling keeps your data, which includes downloaded voice models under
`Pandrator/data/models`, unless you also choose to delete it. An installation
from the old desktop version also keeps its recorded voices, its settings and
the XTTS models you trained; they are copied into the data folder before the
old files are removed. The stock XTTS model is not copied, as it is downloaded
again when needed. These places in
your user profile are shared with other programs and are not removed:

| Folder on Windows | What | Used by |
| --- | --- | --- |
| `%LOCALAPPDATA%\rattler\cache` | Pandrator's packages, about 1.7 GB | Pandrator installed with 0.20.8 or older, other Pixi projects |
| `%USERPROFILE%\.cache\huggingface` | The sentence model, about 0.6 GB | Pandrator 0.20.8 and older, other Hugging Face programs |

From 0.21.0 a new installation keeps both inside its own folder, and so does an
older one on another drive than your profile. An older installation on the same
drive keeps its packages where they are, so that they are not downloaded again.

## Safe maintenance checklist

- Confirm the workspace and data root.
- Let active jobs finish or cancel them cleanly.
- Review the exact update, repair, or uninstall plan.
- Check available disk space and download integrity.
- Back up irreplaceable projects and voice material.
- Keep the previous working runtime slot until activation succeeds.
- Save a report for support after a failure, and read it.
- Verify important sessions and one local service after maintenance.
