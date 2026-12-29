# Pandrator 0.22.2 changes

Changes since [0.22.1](release-notes-0.22.1.md).

## Updating

- **Versions.** Pandrator 0.22.2 and MCP 0.9.15. Manager 0.9.43 is unchanged, and so is the database.
- **Books you have cleaned** stay as they are. Clean one again if chapters were missing or paragraphs were cut.
- **Recordings** stay usable. Where the words of a passage have changed since it was recorded, the recording is marked and you decide.

## Reading books and texts

- **What was left out.** Every cleaning keeps a list of the passages it left out of the narration (contents, notes, publishing details), with the reason and the place. One click puts a passage back, and you can take that back too.
- **Run cleaning** does what its two buttons say: by the settings, or with a language model. Before, it always asked a language model, also when that was switched off, and hid why it failed.
- **PDF.** Paragraphs are no longer cut at years, initials, notes and page breaks. Words divided at the end of a line are joined in Cyrillic and Greek too.
- **Chapters** are found by one set of rules in PDFs, EPUB 3 books and plain text, also when their numbers are written as words, and in Chinese and Japanese. The first paragraph of a chapter is read even where the book gives the chapter its name only in the table of contents.
- **EPUB.** Title, author, language and cover are taken from the book unless you wrote your own.
- **WebP covers** work on Windows too. An export with one was refused there.
- **Chapter names** appear as the book writes them. An export after renaming a project has the new title.
- **Encodings.** Text and subtitle files in older encodings of seventeen languages can be imported. A file with a few damaged characters is read and says how many; one that cannot be read is refused when you upload it.

## Preparing speech

- **Both Generate buttons** use the same words: your pronunciations and "optimise while generating" are followed on the Generation page as well.
- **Text settings that changed** after the blocks were made are pointed out before anything is recorded, and edited blocks are never cut again without asking.
- **Sentences** end where they end in Hindi, Arabic, Urdu, Armenian, Ethiopic, Burmese and Khmer. XTTS gets shorter blocks in Japanese, Chinese, Korean, Russian, Arabic and Hindi, so that it speaks them whole.
- **A plan you have reviewed** is never prepared again by itself.
- **Headings** cannot be merged into the text by mistake.
- **Voices of another language.** Before dubbing into a new language Pandrator asks for a voice, and the list of voices opens on voices that exist.

## Recording

- **One passage that fails** is marked with the reason that the speech service gave, and the rest of the book goes on. It can be tried again, changed or left out.
- **A new recording that fails** leaves the one before in place and says so.
- **A corrected pronunciation** offers exactly the passages with that word again.
- **Recordings that say an older text** are marked, on the Generation page and before an export.
- **A computer that sleeps** no longer fails the job it was working on.
- **An interrupted voiceover** goes on where it stopped and records only what is missing. If you have chosen another voice since, the earlier passages are recorded again with it, and Pandrator says how many before it starts. Passages you recorded differently on purpose stay.
- **A held or stopped job** no longer keeps other projects waiting, and Pause works while a speech service is not answering. A cancelled or failed attempt is shown as what it is.
- **Long audiobooks** of more than 12 hours can be assembled in every compressed format.
- **Notifications.** The title of the browser tab shows the progress of long work, and Pandrator can tell you when it has ended or failed.

## Subtitles

- **Japanese and Chinese captions** are exported without added spaces and can be split at their sentences.
- **An export of subtitles** records no speech.

## Assistants (MCP 0.9.15)

- A plan is carried out with the settings it was made with, and only once.
- The passages left out of a narration can be listed and put back.
