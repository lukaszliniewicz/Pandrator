# Pandrator 0.21.1 changes

Changes since [0.21.0](release-notes-0.21.0.md).

## Updating

- **The database does not change.** 0.21.0 can open the data folder again afterwards.
- **The Manager is new (0.9.39)**, and so is MCP (0.9.11). Update the Manager first: from this version on it installs the released version of Pandrator.
- **Clean a source again** if its audiobook lacks a passage. PDFs are read anew at the next cleaning.
- **Check PDFs** that you cropped or covered with an earlier version.
- **Passages that a fault touched** (words in capitals with accents, lines wrapped by hand, marks read aloud) are recorded again when you prepare the narration again. The others keep their recordings.

## Books

- **EPUB.** Paragraphs that begin with "London" or "New York", or mention a copyright or an ISBN, stay. So do introductions, and books that sit in a single file. A passage of prose is left out only when it carries two different legal phrases itself.
- **Line breaks** in headings and verse no longer glue words together, and tables keep their title.
- **Notes.** Their numbers in an EPUB are no longer read aloud, a note follows the sentence it belongs to, and **Remove footnotes** removes the notes it recognises wherever they stand. Links to pages, parts and chapters are no longer taken for notes. Notes made by Word are still not recognised.
- **The ornament between two scenes** of an EPUB is a pause.
- **PDF.** A copyright line or a contents box no longer takes its whole page with it. Speakers' names, chapter numerals and short lines are no longer taken for running heads. A few headers of scanned books may now be read aloud.
- **Scanned PDFs.** Without text recognition the source used to be "ready" with nothing in it. Pandrator now says what is missing, and cleaning again after you install it works.
- **Cleaning with a language model** stops with the provider's message when the key is wrong or the service is down, where it ended as completed with nothing cleaned. One deletion may take at most half of the words that are left, or nine tenths when it names the blocks. **Maximum LLM turns** applies when no limits are set for the single phases.
- **Plain text and Markdown.** Lines wrapped at a fixed width are read as paragraphs, a row of asterisks is a pause, and `_never_` is no longer "underscore never underscore".
- **Words in capitals with accents** (ZAŁATWIONE, L'ÉTRANGER) stay whole. A long Korean sentence no longer stops the preparation.
- **Pronunciations** saved for a language are used for passages that name no language of their own.

## Providers and language models

- **Claude** works again with an Anthropic key for translation, correction, cleaning and speech optimisation. Requests went to an address that does not exist. Saved connections need no change.
- **Newer Claude models** (Opus 5.5 and 5.6, Sonnet 5.5 and 5.6, Haiku 5.5) answer at full length. They were cut off after 4,096 tokens. Claude Opus 5.6 is available only to accounts that let Anthropic keep requests for 30 days.
- **Prices.** A request whose price is unknown is no longer shown as free, and a price you enter in Connections is used.
- **Keys** go only to the provider they belong to. An OpenAI-compatible endpoint without a key of its own no longer receives the computer's `OPENAI_API_KEY`: if yours relied on it, enter the key in Connections. A key saved in Connections comes before one in the environment.
- **`.env` files** in the folders above Pandrator are no longer read, and LiteLLM no longer downloads its price list at each start.

## Speech

- **The first narration** of a new project uses the speech model you installed. With several, it is the one you narrated with last. If nothing decides, Pandrator asks you to choose a voice before it starts. A model chosen in a project is never replaced.
- **Voice and audio** shows the model and voice that will speak, and lists only installed models.
- **Qwen CustomVoice** uses its standard speaker when you choose none.
- **Speech services that share an address**, such as XTTS, VoxCPM and FishS2, stay apart. Saving or removing one, or choosing a default voice for it, could delete the settings and the key of another. Removing one asks first. A server you find at another address than the saved one of that name becomes a service of its own.
- **Voices that will be shut down.** Google's preview voices were called shut down, but stay until at least 30 January 2027. On Vertex AI, 2.5 Flash Lite Preview ends on 28 January, 3.1 Flash Preview on 28 February, and 2.5 Flash and 2.5 Pro on 15 June 2027. A plan that uses one says so.
- **Speech options that name a file on the server** are refused with a reason.

## Generation, voices and sounds

- **Deleting a generation run** keeps the recordings you chose. A run that other work still needs cannot be deleted, and cancelling a run that has already stopped no longer turns it into a finished one.
- **Refused edits.** When the Generation page cannot save a change, it names the passage and offers **Try again** and **Discard my change**. The message used to block generation and every link until you reloaded the page.
- **Regenerate marked** and **RVC Marked** cover the whole plan, where they took only the rows loaded so far.
- **Delivery directions** that an assistant adds keep the speakers of a cast, and accepting them keeps protected passages.
- **Long books.** Splitting a passage through an assistant took about 20 seconds in a book of several thousand passages and held up everything else in the project. It takes a fraction of a second.
- **Sounds and music.** Preparing the narration again, choosing an earlier version or accepting a timing repair no longer leaves a project in which neither speech nor sounds can be edited; projects that are stuck recover with the next change. Correcting a passage keeps the sounds of the book in their places. If one needs a new place, the message names the sound and the passage.
- **M4B, MP3 and Opus audiobooks with sounds** can be exported.

## Recordings, captions and video

- **Cuts.** **Rebuild** keeps them and asks before it removes any. The editor warns before unsaved cuts are lost, and a cut changed after the review needs a new review.
- **Captions** keep their words: "Chapter One:" at the start of one was taken for a speaker. Captions with French spacing or an empty line can be exported.
- **Imported and corrected captions** are no longer transcribed again by a later step.
- **Videos.** One with only a voiceover keeps its full length. A mix keeps speech that goes on after the original sound, also in MKV and WebM. An audio-only mix uses the chosen bitrate and has the project's sounds in it.
- **The PDF editor** crops and covers the place you mark.
- **M4B files** are listed as audio and can be played.

## The web interface

- **Over plain HTTP from another computer** you can create projects, generate speech and save again. Recording with the microphone needs HTTPS, and the page says so.
- **Several tabs.** A tab that is open goes on working when you sign in again in another one. A server that cannot be reached is no longer shown as a sign-in form.
- **Settings.** Saving the output page or making an export keeps a project's silences, fades and checks. Negative levels can be typed, and levels outside their range are refused. **Revert to defaults** asks first and leaves alone what the page does not show.
- **Find.** Enter goes from match to match and marks the words; in Advanced mode F2 opens the match for editing. The second Enter used to replace the found words.

## The Manager

- **Released versions.** Installing and updating take the newest release. They took the newest state of the project, which can hold unfinished work. **Repair** brings back the version that is installed.
- **Uninstalling.** Opening Pandrator during a removal no longer disturbs it. A failed removal keeps the export you asked for and says where it is.
- **Old installations.** Voices, settings and trained XTTS models of the old desktop version are copied into the data folder before it is removed, and removing XTTS is refused while a trained model has no copy. The old source installer has no uninstall command any more; use the Manager.
- **Kokoro on Linux** installs on a computer without a compiler and starts on one without eSpeak. Until now it needed both from the system.
- **Changing the network access** takes effect at once, also when a part of Pandrator had stopped. If the change fails, the old access comes back.
- **Proxies.** Behind an HTTPS proxy on this computer the Manager sees the real visitor, who then has to sign in. A proxy on another computer is not supported. Behind a company proxy, updates no longer fail.
- **The launcher** renews itself when a newer Manager starts and nothing runs from it. In 0.21.1 it did so during an update as well, which made updates of the Manager from inside the program fail; [0.21.2](release-notes-0.21.2.md) corrects that. To be sure that you have the newest one, run the new download once.

## Accounts and security

- **Projects.** Every request about a project is checked against the rights of the account first. Until now, an account with view-only access could change parts of a project, and somebody who had left it could still read parts of it. An installation with one account is not affected.
- **Checking a project's files** no longer shows where they are on the server.
- **Request options** that would lead a language model request to another service are refused when a provider is saved, and left out of requests.
- **Access tokens** need the right to read (`app.read`) besides the right to write or to start work in every request about a project. To time subtitles they need the right to start work (`app.run`) too.
- **Releases signed with the first key** are accepted only up to the last one it signed.
