# Pandrator 0.22.1 changes

Changes since [0.22.0](release-notes-0.22.0.md).

## Updating

- **Versions.** Pandrator 0.22.1, Manager 0.9.43 and MCP 0.9.14. The database does not change.
- **Transcribe again** a recording whose sound starts late or has gaps, if its captions were out of step: the new transcript carries the right times.
- **Speaker labels** that Whisper, Parakeet or Qwen gave in earlier versions were not reliable. Transcribe again where they matter.

## Video and sound

- **Captions, waveform and dub stay in step** when the sound of a recording starts later than its picture or has gaps, and long dubs no longer drift ahead of the picture.
- **Edited recordings with hundreds of cuts** keep their captions in step, and can be rendered on Windows.
- **Export** takes videos of any size, 10-bit video on NVIDIA and AMD cards, and folders with an apostrophe in their name. Subtitle tracks carry their right language.
- **Exported files** keep the letters of the project's name. The audio format you chose is used.
- **Files your browser cannot play**, AVI for example, get a playable preview in the recording editor.
- **A finished edit** can be played and downloaded where it was made. Asking for a new proposal no longer marks the finished video and its translations as out of date, and an edit that waits for an assistant can be cancelled.
- **Links.** Videos keep their full title, playlists are refused at once, and failed downloads leave nothing behind.

## Transcription

- **Speaker recognition** with Whisper, Parakeet and Qwen tells voices apart.
- **More files and languages**: `.ts`, `.mpg`, `.wma` and similar formats, Norwegian and Filipino. Pandrator says when a recording is not in the language it was transcribed in.
- **Cloud transcription** repeats a part that failed, stops when you cancel, notes the language it heard, and no longer waits for the graphics card.
- **Chinese and Japanese captions** follow the words, and recordings can be cut inside a caption.
- **Quick Transcribe** says why it failed.

## Subtitles, translation and dubbing

- **The subtitle editor marks captions** that are too fast to read, too long or too short, and an export says how many there are.
- **Undo** covers checkboxes and earlier steps. If somebody saved first, your changes are kept beside the newer version.
- **A translation opens beside its source.** WebVTT captions, from YouTube for example, are imported without their markup, and a file in an old encoding gets a clear message.
- **Translation uses the input chosen on its card.** Switching the glossary off, or removing a term, takes effect in the next translation.
- **DeepL** handles long files in Cyrillic, Greek and Asian scripts, and continues where it stopped.
- **Recordings without speaker labels** are translated in whole sentences, and subtitles without punctuation, in Thai or Chinese for example, can be turned into speech.
- **Generating several languages** makes only the missing or changed recordings, and tells you how many before it starts.

## Working in Pandrator

- **Go straight to a passage** of a long book by its number, find words in it, and let the page follow the voice. The list stays where you are after you choose a take, split or search.
- **Settings dialogs store only what you changed**, and closing one by accident asks before your changes are lost.
- **The new-project dialog** keeps the choices for subtitles and sound, and says what a project cannot use.
- **Text cleaning, audio checks and recording jobs** update by themselves and recover after a short interruption. A button pressed again does the work again.
- **The run history** stays complete after many single passages were made anew.
- **Moving a project to the trash** can be undone at once.
- **Refusals** name the field and the reason. Messages say project instead of session and link to the setting they mean.
- **Scanned PDFs** with JPEG 2000 or JBIG2 pictures can be seen in the PDF editor. If Calibre is needed for a DOCX or MOBI file, Pandrator says so.
- **People who open a project through a link** can play, download and keep reading.

## Looks

- **The light theme is neutral**: white and grey. Fields look like fields on every page, and errors are red.
- **The status bar** appears only when something is running, playing or has failed, and no longer covers buttons.
