# Pandrator 0.21.3 changes

Changes since [0.21.2](release-notes-0.21.2.md).

## Updating

- **The database does not change.** 0.21.2 can open the data folder again afterwards. The one exception: if another Administrator has taken over from the first one, going back needs the backup from before the update.
- **The Manager is new (0.9.41)**, and so is MCP (0.9.12).
- **Accounts.** If several people use your Pandrator, pronunciations they added so far stay in the owner's dictionary: Pandrator cannot tell whose they were. Move them by hand if you need to.
- **API tokens** can be created only in a signed-in browser or with `pandrator auth token create`. A script that made tokens with a token has to change.
- **Scripts that use MCP** and repeat the call a plan suggests must add the confirmations themselves.

## Books and narration

- **Chapters have room.** New projects pause for 3 seconds before a chapter heading and 1.75 seconds after a spoken chapter title. Both are among the audio settings, **Pause before a chapter heading** and **Pause after a chapter title**. Projects you already have sound as before until you set them. By Patrick Nadeau ([#276](https://github.com/lukaszliniewicz/Pandrator/pull/276)).
- **A changed pause** needs a new assembly only, no new speech. Audio you finished with 0.21.2 stays as it is until you change a setting or a passage.
- **Preparing the narration again** keeps the passages you removed and the chapters you marked. If the text is divided so differently that some have no place any more, the plan says how many.
- **Leaving the page** right after **Generate audio segments** no longer loses the start.
- **Your own pauses** stay when the text is optimised or the narration is prepared again, and marks you cleared do not come back.
- **Automatic mode.** A voiceover that was interrupted no longer stays "running" for ever, and can be continued.
- **Words before a colon** are no longer lost from optimised speech.
- **Covers** may be greyscale, palette or 16-bit PNGs; the export stopped at 90 % before. The Output page shows the cover also in a project with hundreds of recordings.
- **Video books in Chinese, Japanese and Korean** find their font on Windows and on Linux. Before, they stopped with "The selected font lacks …".
- **File names** in Cyrillic, Chinese, Japanese and other scripts, and very long ones, can be uploaded and used.

## Voices and speech

- **Recordings.** Pandrator asks before it throws away an unsaved recording or unsaved changes of a voice. New reference voices are no longer marked as English.
- **ControlFoley** works without a negative prompt. When a sound fails, you see the engine's reason.
- **RVC models** keep the name of the file you uploaded. Uploading one again replaces it only once the new files are in place, and two uploads no longer get in each other's way.
- **Keys of speech services.** A key saved in Connections comes before one in the environment. An endpoint of your own no longer receives the computer's `OPENAI_API_KEY`: if yours relied on it, enter the key in Connections.

## Translation, captions and video

- **Translation projects.** Correcting a translation no longer marks its finished job as failed, and retrying the unfinished languages leaves the ones you edited alone.
- **A translation or correction** that failed or was cancelled can be continued, also with web research on.
- **The same language twice.** Pandrator refuses to translate a text into the language it is in, before it costs anything. Regional variants such as `pt-BR` remain possible.
- **Burned subtitles in two languages** appear at their own times, without overlapping, and fit upright videos, those of phones included.
- **On Windows**, an export no longer fails at the end when the title of the recording has letters outside the system's own alphabet.
- **YouTube import** uses the current yt-dlp.
- **Italics, bold and line breaks** of a caption show in the burned subtitles, and words in angle brackets such as `<Music>` stay.
- **A dub from captions alone**, without a recording, no longer stops at the transcription, also when the text is optimised for speech.

## Projects, connections and pronunciations

- **Pronunciations** for a single project can be created and found again. With several accounts, everybody has a dictionary of their own, and a team's projects use the team's.
- **New projects.** An audiobook started from Home has a language, and **Translate** asks for the language first.
- **Connections.** Prices and temperatures of language models can be saved again, and removing a connection asks first.
- **On a small screen**, the buttons of tall dialogs can be reached, and the Sources page of a project is no longer cut off.
- **A page that does not exist** says so and offers a way back.
- **Another Administrator** can take over from the first one without settings and voices breaking.

## Installing, updating and repairing

- **Interrupted downloads** go on where they stopped, also after a restart of the Manager.
- **When the first start fails**, the Manager says why and offers to try again. An update that cannot start leaves your previous version running.
- **Repair installation** replaces a damaged installation. It could leave the damaged one in place and report success.
- **The tray icon** keeps working after the Manager is updated or restarted, and tells you when an action failed.
- **Proxies.** Pandrator starts on computers that use one. A change of the access settings that fails is undone completely.
- **When the disk is full**, Pandrator says so. Database errors in messages and logs no longer contain passages of your text.
- **Removing Pandrator** leaves no empty folder behind.
- **Download diagnostics** leaves out the names of your files, your computer's network names and more kinds of keys.
- **The guide** explains how to save your library and put it back.

## Security

- The consent page for assistants follows the same limits for wrong passwords as the sign-in page, and records them.

## Assistants (MCP)

- **Costs and providers.** Assistants no longer agree for you to costs or to sending text to a provider: the plan names what has to be confirmed, and they have to ask.
- **Dubs** speak the finished translation, and every plan names the text and the language it will read.
- **Captions.** SRT and WebVTT are imported completely, or the message names the caption that cannot be read. Captions of long films can be corrected.
- **Pauses.** `silence_after_ms` sets a pause after a passage by hand and `clear_silence_after` takes it away. A pause in the `run_override` of a generation run no longer counts for that run's assembly: set it in the project or give it to the assembly.
- **Voices.** A voice for audio.cpp can be set without naming the model, and changing the style keeps the chosen model and voice.
