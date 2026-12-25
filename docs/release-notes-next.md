# Next release

## Subtitles, corrections and translations

- **A space before an apostrophe stays.** Subtitles put together from several captions lost it in front of words such as `’t` in Dutch or `’n’` in *rock ’n’ roll*. A Dutch correction could not be finished because of this.
- **A caption split for its length keeps its speaker.** When an assistant split a long caption, each part counted as a new person speaking. Now a part starts a new turn only if the assistant says so or names another speaker. Projects that were split earlier stay as they are, because their data does not show why a caption was split.
- **Text that does not fit is refused at once.** A batch of corrections or translations is checked when an assistant hands it in, and the answer names the captions to change. Until now the check came after the last batch, and all the work could be lost. If the finished text is still refused, only the batch concerned opens again.
- **An interjection no longer blocks a correction.** When one person said something during a long passage of another, the finished text could be refused although nothing in it had changed.
- **Listening to a caption again takes seconds to start.** Each request read the whole video twice. For a caption 25 minutes into a 917 MB video, cutting out the sound took 0.9 seconds instead of 36, and checking the video no longer means reading it.

## Models

- **On Windows, language models start without an internet connection.** The LiteLLM package for Windows contains damaged word lists and downloaded them again when it was first used. Without a connection, no language model worked, not even one on the same computer. Pandrator now repairs the lists itself.

## Pandrator Manager

- **Uninstalling on Windows removes everything it should.** The uninstaller could leave a folder named `.pandrator-manager-uninstall-…` with a copy of the Manager's program next to the `Pandrator` folder. The script that removes them never started.
- **RVC starts on Windows when the path to Pandrator contains a space**, as in `C:\Users\Jan Kowalski`.

For everything up to now see the [0.20.6 release notes](release-notes-0.20.6.md).
