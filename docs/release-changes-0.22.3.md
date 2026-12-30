# Pandrator 0.22.3 changes

Changes since [0.22.2](release-notes-0.22.2.md).

## Updating

- **Versions.** Pandrator 0.22.3 and MCP 0.9.16. Manager 0.9.43 is unchanged, and so is the database.
- **XTTS settings** you changed earlier now take effect. If you did not hear a difference then, check them.
- **Shared installations.** Other accounts can use a model or speech server on that computer or in its network, such as Ollama, only at an address that an administrator allowed. This holds for addresses entered before as well. For the owner nothing changes.

## Voices and speech

- **XTTS settings** reach the model wherever you set them. A speed that a model does not know is left out with a note instead of failing the voiceover. ElevenLabs speeds go from 0.7 to 1.2.
- **The voice you chose** is used by the automatic workflow too. It took the voice library's present state instead of the copy your project keeps.
- **A damaged voice recording** is reported as one, preparing a voice can be cancelled at once, and a cloned Qwen voice that the server lost is named.
- **Long passages** no longer stop a voiceover when their spoken form grows past the chosen length.
- **Speech markup** in a text is refused before any paid request.
- **On Windows,** listening to a voice while a recording runs with audio.cpp waits its turn. It could fail with "Permission denied", in the recording too.

## Voice conversion (RVC)

- The project's own switch works: every new recording is converted.
- Pandrator asks the service first and stops if it is not there or no longer has the model. Before, a whole book could keep its old voice and count as converted.
- A recording that already has the chosen voice is not converted again.
- The recordings you chose are converted, passages with several voices too, and a paused conversion goes on converting.

## Sounds and music

- Loud speech with loud music is no longer distorted. New music under speech starts 12 dB lower.
- Music that is longer than the recording ends with it and fades out.
- The panel says why sounds are not in a recording, and when a new mix failed while the earlier one is still there. A sound that lost its place gets a new one with **Place again**.

## Exports

- **Your current recordings** comes first on the Output page: the recording you chose for each passage, whichever run made it. Recording edits can be exported this way too.

## Large files

- An upload that was interrupted goes on where it stopped: choose the same file again within a day. A part that fails is sent again by itself.
- **Stop upload** ends an upload and removes what was sent. Too little room on the disk is said before it starts.
- XTTS models can be uploaded in the browser. Their files were larger than Pandrator accepted.
- Project bundles of more than 1 GB can be imported.

## Working together

- **Project links.** A guest with a "Manage project" link can make recordings with the voices you chose, from the upload to the finished file. The services, the models and the library of voices stay yours: a guest works with those of the project, sees them as chosen by its owner and cannot download the recordings behind a voice. The project itself can no longer be moved to the trash through a link. The list of links says which ones still work, and why others do not.
- **Copies in a shared workspace.** Projects whose recording was attached or changed can be copied, reviewed pronunciations go with them, and a copy waits until there is enough room on the disk.
- **Folders and programs of the computer** are shown only to its owner.
- **Permanent deletion** also removes corrections sent through review links and the text kept by earlier copies. It no longer fails because of an assistant's unfinished work. Voice previews go after 30 days unless a voice was made of them.

## Where your text goes

- A plan names every service that will get your text, step by step, with its address. It asks before anything goes to a service outside your own network. A model on your own computer is no longer called an unresolved provider. Web research is named as well: the service that gets the search terms, and the model that reads the text for them.
- The check of a caption with another recogniser says why it failed.
- An EPUB that unpacks to an enormous size is refused instead of filling the memory.

## Assistants (MCP 0.9.16)

- When Pandrator refuses something, the assistant is told why. A wrong argument is named, with what the tool takes.
- After a finished step the assistant is offered a next step that works.
- Lists of passages and voices are shorter by default. `view="full"` gives everything.
- Choosing another recording answers with the one that was chosen.
- Subtitles of long films can be read and corrected in parts, and answers about them are much smaller.
- Find and replace takes plain text, such as "Dr." or "C++", unless a pattern is asked for.
- A subtitle file imported over an existing one replaces it as a new version.
