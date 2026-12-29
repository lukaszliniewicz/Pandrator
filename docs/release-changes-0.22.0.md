# Pandrator 0.22.0 changes

Changes since [0.21.3](release-notes-0.21.3.md).

## Updating

- **Versions.** Pandrator 0.22.0, Manager 0.9.42, MCP 0.9.13. The database does not change if you come from 0.21.
- **Sound effects.** Pandrator uses the model that the Manager has installed. If you have only the older one, the current one is downloaded once (1.7 GB) when you next make a sound.
- **XTTS training** is gone, with its page. Models trained elsewhere can still be uploaded, in the settings of the Generate audio step.
- **Update XTTS v2** if you have it. An installed one listens on every network the computer is in; the updated one listens on this computer only.
- **The old command line installer** (`pandrator-installer`) is gone. The Manager finds what it installed and takes it over, under **Maintenance**.
- **Settings that had no effect** are gone: sentence splitting and paragraph detection of the text step, and eight speech settings that nothing read. What was made with them stays valid.
- **API routes** that no part of Pandrator used are gone. If you have scripts, compare them with `openapi.json`.

## Installing and opening

- **The Manager asks what you want to do** and suggests a model that suits the computer. The plan shows the real size of the download, with the model that finds the sentences of a book (540 MB).
- **At the end you hear your new voice.** If the graphics card cannot be used, speech runs on the processor and the page says so.
- **Pandrator has an entry in the Start menu or the application menu**, and on Windows under **Installed apps**. The entry opens Pandrator, and the Manager only when Pandrator is not installed.
- **Start at login is your choice**: in the first plan and under **Maintenance**. New installations start with it off, older ones keep what they have. On Linux it works again, also from a folder with spaces or a dollar sign in its name.
- **An older download** opens the installed Manager and no longer replaces it. A folder that was mistyped no longer becomes a second, empty installation.
- **A smaller installation.** On Linux 1.8 GB instead of 2.5 for each version that is kept.
- **Interrupted downloads** of the Manager continue where they stopped.
- **Antivirus programs and company networks** that inspect connections no longer stop the installation on Windows: the Manager trusts the certificates that Windows trusts.
- **Models** can be installed on exFAT drives.

## Updating, repairing and removing

- **If an update cannot upgrade your library**, Pandrator goes back to the version before and says why. If an update of the Manager fails or is interrupted, the previous Manager comes back.
- **Copies of the library** that Pandrator makes before an upgrade: the two newest are kept, older ones go, and there must be room for one before it begins.
- **A damaged library** is called damaged, and the self-check finishes also when the library cannot be read.
- **The self-check takes seconds.** Reading the whole library is a step of its own: it shows its progress, and the page keeps the date and the result of the last one. **Save a report for support** is faster and holds the log of the engine that failed.
- **Importing an old installation** is done on the Manager's page only. It also brings along what lies behind links inside the old installation, and a library whose last change was cut off. If this installation has a library already, the page says that the older projects are not in it and where the old library was put.
- **Uninstalling** works when folders are linked to another drive or an assistant such as Claude Desktop is connected, and the page says where your projects stay.
- **A Manager that runs for weeks** no longer loses its files when the system clears its temporary folder.
- **Pixi 0.87** closes a fault by which another user of the same Windows computer could change what is installed.

## Starting and running

- **Pandrator opens at once** after a restart, while speech engines still load, and an engine that is starting can be stopped.
- **When a program does not start**, the Manager names the reason and shows its log.
- **A port that is in use** is named on Windows as well, with what to do.
- **When Pandrator does not answer**, a bar on the page says so. What you typed stays, and the page catches up by itself. A page left open over an update asks to be loaded again.
- **Actions that fail** say so where you pressed the button, and progress no longer stands still every 25 seconds.
- **The memory of AMD and Intel cards** on Windows is recognised, so the list of models can say what fits.

## Voices and speech

- **A new installation asks who should read** and leads you to the first voice, before it asks for a text.
- **A speech server of your own**: Pandrator shows what it found at the address, and you can hear a sentence before you save. Addresses behind a path, a proxy or a key work. A card shows when the server last answered.
- **A voice sample that is too long** for a service is named, with the length it takes, and can be cropped on the page. A refused voice design no longer blocks its name.
- **Kokoro's Japanese voices** work, and Kokoro no longer reads "no." at the end of a sentence as "number".
- **Wrong settings are reported at once** instead of after minutes, and a short fault in the network no longer ends a run with Eleven v4 Turbo.
- **The list of voices** opens sooner, above all with many services.
- **Speech services** that you saved earlier show the current models and prices. Services opened from a team's project belong to that team, and a service switched to the local copy stays on the page.

## Books, transcription and translation

- **Audiobooks** are exported as M4B with chapters and a cover unless you choose otherwise, also when an assistant made the project. The title of one book is no longer carried to the next.
- **Burned-in subtitles and video books on Windows** work in every installation. The FFmpeg that the Manager installed there could not draw text, so both ended with an error unless another FFmpeg was on the computer. A second one (37 MB) is now installed for them.
- **Exports and imports on a busy Windows computer** no longer stop with "Expecting ',' delimiter" now and then.
- **Burned-in subtitles and video books** also work when your user name or a folder has an apostrophe in it, on Windows and on Linux.
- **Reviewed pronunciations** are found when a name is written with a no-break space, and a passage that says a name twice is not sent to the language model again.
- **Transcription** says what is missing before you upload a file, and offers an engine that is ready.
- **Finished transcripts and cleaned texts** are recognised after an update. Before, many were made again because an unrelated setting had changed.
- **Language models.** If a model refuses, cuts off or sends nothing, the run stops at once and says why. Limits are waited out as the provider asks. **A saved key stays with the server it was entered for**: when a connection leads elsewhere, it asks for a key.
- **Costs** include what a request that was refused or cancelled had already used, and a cancelled job is called cancelled, not failed.
- **Connections** can be tested in half a minute at most, with the real reason, and the last one can be removed.

## Assistants

- **Claude Desktop, Cursor and VS Code** get ready-made settings; the one for Claude Desktop holds no key.
- **A Pandrator on another computer** can be connected in the order the guide gives, also without a browser.

## Pages

- **Fields and errors** are easier to see, also in dark mode, and a dark page is dark from the first moment.
- **The Manager's page** keeps the keyboard's place and reads out only what is new.
- **Pandrator opens** in a browser that blocks storage.

## For developers

- The source is 12,000 lines shorter, although it does more. Gone are, among others, the old installer, the old dubbing pipeline and the second route for speech through LiteLLM.
- On Windows the tests run on the versions people install (`pixi.lock`); on Linux they run on the newest ones allowed, so that a change elsewhere is noticed early. SQLAlchemy is 2.1.
- The rules of the workflow's steps have a module of their own.
