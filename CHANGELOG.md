# Changelog

What changed for people who use Pandrator. Every release has its own notes, with the downloads, on
[GitHub Releases](https://github.com/lukaszliniewicz/Pandrator/releases); this page keeps the last versions.

## [0.23.6](https://github.com/lukaszliniewicz/Pandrator/releases/tag/v.0.23.6)

### Updating

- **Versions.** Pandrator 0.23.6 and MCP 0.9.20. Manager 0.9.48 has not changed.
- **The database** does not change if you come from 0.23.3 or later.

### Subtitles

- **Every subtitle can be changed.** Until now, a quarter to a half of the subtitles of a recording could not be split, joined or timed, because each one was part of a longer sentence. Now you can split between any two words, join neighbours of one speaker, move the times and delete, everywhere.
- **What you save is what you export**, line breaks and times included, also in the picture of a film. Before, an export laid the lines out once more. If you correct a sentence under **Spoken passages** later, or accept somebody's correction, the subtitles keep their places and only the words change.
- **Lay out again**, in the tools of the review, divides the whole text anew by your line length and reading speed. It asks first, and the version before stays in the list. If you change a limit, the subtitles that exceed it are marked, and nothing is moved.
- Nothing changes for your present projects until you save subtitles in them.

### Checking by link

- **Several people can check one text at the same time.** Until now the first corrections that were accepted, or any change of your own, shut out everybody else's. Now each corrected sentence is laid on the text as it is today. Only where two people changed the same sentence differently do you see both and choose.
- **"Nothing to correct" can be handed in.** Somebody who reads everything and finds no mistake can now tell you so.
- A link no longer closes because you changed a setting or saved a newer version.

## [0.23.5](https://github.com/lukaszliniewicz/Pandrator/releases/tag/v.0.23.5)

### Updating

- **Versions.** Pandrator 0.23.5, Manager 0.9.48 and MCP 0.9.19, which has not changed.
- **The database** does not change if you come from 0.23.3 or 0.23.4.

### Voices

- **The list of voices comes at once.** Every opening and every typed letter used to put all speech services together again, with some three thousand voices. Pandrator now answers with what it last knew, and looks at the services again in the background. If something has changed there, the open page shows it by itself. Only the first look after a start, or after a change of the speech settings, takes as long as before.

### Cutting a recording

- **No click where two pieces meet.** The sound fades for a hundredth of a second on both sides of a cut. Picture, sound and subtitles stay exactly in step.

### The Manager

- **On newer Linux systems, such as Fedora 44, the Manager can talk to the system again.** It handed its own libraries to the system's programs, and some of them ended at once. That is why the tray icon was never renewed after an update there, and why Pandrator stopped when the icon's service was restarted. Some graphics cards could go unrecognised for the same reason.
- **On Windows, a Manager that once ran as administrator no longer locks you out.** Its next ordinary start ended with "Access is denied". New folders now belong to you in any case. An old one is mended when the Manager runs as administrator once more, and the message says so.
- **Finish undoing** leaves nothing behind: a paused narration goes on, the transcription engine you chose at its installation counts at once, and if Pandrator does not start again by itself, the page says so.
- **The assistant server starts** also when the Manager was just changing something while Pandrator was opened.

### Also

- If a project cannot be copied because a file is missing, the message names the file and no longer the folder on the server.

## [0.23.4](https://github.com/lukaszliniewicz/Pandrator/releases/tag/v.0.23.4)

### Updating

- **Versions.** Pandrator 0.23.4, Manager 0.9.47 and MCP 0.9.19, which has not changed. Update both: speech goes on during a download only when both are new.
- **The database** does not change if you come from 0.23.3.

### Downloads and updates

- **Speech goes on while the Manager downloads.** A new speech model, or an update of Pandrator, used to stop the service first and fetch gigabytes afterwards. Now everything is fetched and prepared beside your work. Then the Manager waits until the narration has finished, and the service is away for the change alone. If you cancel during the wait, nothing was stopped.
- **An operation that was interrupted ends well.** After a power cut, a restart or a full disk it goes on where it stopped, or puts everything back as it was. What cannot be put back at once, because another program holds a file for example, is named, and **Finish undoing** does the rest later.
- **An update never leaves the old version running.** That could happen when an assistant began it, or with "Update all".
- **The tray icon follows its Manager** after an update, also where the Manager cannot restart it. Until now an old icon could stay until the next login, and with this one update, from 0.9.46, it still can. (On newer Linux systems, such as Fedora 44, this holds only from 0.23.5 on.)

### The Manager

- **One Manager at a time.** After sleep or a corrected clock a second one could start beside the first, and an update could stop for the same reason.
- **On Linux, Pandrator and its narration go on when the icon's service is restarted** or the icon fails. **Quit tray** in its menu does what it did before: on older systems, such as Ubuntu 22.04, it ends both. (On newer systems, such as Fedora 44, all of this holds only from 0.23.5 on.)
- **The tray and an open Manager page cost next to nothing.** Each used to read about 42 MB a minute from the Manager, even when nobody looked; now it is less than 20 kB.
- **"Check" offers a repair only where one helps.** A stopped service gets **Start**, a part that is damaged gets **Review repair**, and everything else gets one sentence that says what to do.
- **Removing Pandrator** first looks whether something of it still runs, says what that is, and removes nothing until it has ended.
- Old copies of Pixi are deleted once nothing needs them (70 to 90 MB each).
- On the command line, `update` leaves a Pandrator that was stopped as it is and says how to start it.

### In your network

- **One network only.** Pandrator and the Manager can be opened at the address of one network, such as that of your VPN. The Manager did not start that way.
- **Every host name you trust works for signing in to the Manager**, also behind an HTTPS proxy.
- When the address is missing, because the VPN is not connected, the Manager stays reachable on this computer and says so.

### When something goes wrong

- **Activity** shows a job as finished that ends just while the page is being opened. In 0.23.3 it could stay on "Running" until something else happened.
- **Ending the work of an assistant.** The question before it no longer closes by itself when the page is brought up to date in that moment.
- **Logs can be read.** In `worker.log` every job writes its beginning, its end and its result, and each of its lines carries its number. An unexpected error on a page shows a reference that leads to the line in the log.

For those who run Pandrator from source: LiteLLM is 1.101 now. Its security notice concerns the semantic cache, which Pandrator does not use.

## [0.23.3](https://github.com/lukaszliniewicz/Pandrator/releases/tag/v.0.23.3)

### Updating

- **Versions.** Pandrator 0.23.3, Manager 0.9.46 and MCP 0.9.19. Update the Manager first: it brings the text recognition.
- **The database** changes at the first start. With a library of several gigabytes this takes a few minutes. 0.23.2 and older cannot open the data folder afterwards, so make a backup first if you might want to go back.

### Books and scans

- **Scanned PDFs can be read on your own computer.** Install **Text recognition** in the Manager (270 MB to download, about 630 MB on the disk), and Pandrator reads the pages that are only pictures, without sending them anywhere. Latin scripts and Chinese and Japanese are recognised by themselves; for Cyrillic, Greek, Korean, Arabic, Thai and Indian scripts, name the language in the cleaning settings. The cleaning page says which pages could not be read and offers the installation there.
- **Plain text, Word and MOBI files get chapters.** "Chapter 3", "Kapitel 1: Der See", "Rozdział drugi" or "Epilogue" on a line of its own is marked, so the audiobook has chapter marks and the pause before a chapter. A project you have cleaned already stays as it is until you clean it again.
- **Chapters of PDFs begin at their headings.** "Stave One", with the title below it in smaller type, was taken for a book and its author and got no mark; the mark went to a later page, where the line at the top of the page was read aloud as well.
- **Cleaning a PDF with a language model takes fewer requests**: 16 instead of 35 for *A Christmas Carol*, in my trial with one model. **Stop** no longer waits for a request that is under way, which could take ten minutes.
- **Notes in books that were saved by Word** are recognised. Until now their numbers were read aloud in the middle of the sentence.
- **Books with long tables or thousands of notes** are read in seconds; a table of 1,000 rows took over two minutes.
- The cleaning page lists running heads apart from page numbers.

### Transcription

- **A transcription on your computer shows how far it is.** It stood at one value from beginning to end, so a film of two hours looked like a program that hangs.
- **On Windows, progress is shown as it happens.** The bar of an export could stand still to the end, because Pandrator overwrote what the program in the background had reported.
- **Every word gets its speaker** when you let a transcription tell speakers apart. A change of speaker inside a passage was lost; now the passage is divided there. This needs audio.cpp and its model for telling speakers apart (107 MB, fetched once).
- **Nothing is thrown away.** With MOSS, one passage that could not be timed cost the whole transcription, which may have taken an hour. It now keeps the times MOSS gave it.
- **Captions are timed to the spoken words much sooner**, because the model is loaded once and not for every caption. A hyphen or a number such as "1,000" no longer costs a caption its times.
- When a local engine fails, you read the line that names the cause and no longer its whole log. A quick transcription in the cloud says which setting or limit is wrong.

### Voices and speech

- **A voice by default.** A voice's page has **Use by default for German** (or whatever its language is), and projects without a voice of their own take it.
- **Speech services that the Manager runs** stand on the page of speech services, where you can make one the default or use it at another address.
- **A new recording of a voice** can be taken up for one speaker of a cast. The page says first how many recorded passages that changes.
- **Transcribing a voice sample** may take longer than two minutes and can be cancelled, and its text is kept for your review when you leave the page.
- **Pronunciations hold for regional languages**: an entry for English also applies to British and American English. The list shows all entries, where it used to stop at 500, and keeps its place when you change one.
- **Speakers of a long book** are analysed without reading the whole book for every batch, and an interrupted analysis goes on at once. Until now a part of it stayed locked for an hour.
- **Timing repair of a voiceover goes on** when the speech service refuses one passage. Joining passages keeps their pauses, voices and directions.
- **Sounds and captions stay in step with each recording**, also after silence was trimmed or the speed changed; in one case a recording stood 0.8 seconds too late.
- **About 1 GB of memory is given back** once a text has been divided into sentences.
- A voice that is ready stays in the list of ready voices; it dropped out a minute after its service had last been asked. Ming3 voices have their default voices again.
- The sound playground keeps its description, settings and takes while you look at the library.

### Translations and captions

- **Bring in subtitles you already have.** Every language has **Import subtitles…**, for the original or the translation, and says before it stores anything which captions do not fit. A new project can take a recording and its subtitles together, and then nothing is transcribed.
- **A reviewer can see the original and play the video.** You decide both when you make the link. Links you made before show neither.
- **Work on several languages** can be seen and stopped from any browser, also after a restart.
- Refreshing only the subtitles of a language no longer makes its whole voiceover again.
- When a language cannot be added, the page says why: a full disk, a missing file, or a change made in the meantime.

### Pages

- **Activity** lists all jobs of a project, with names you can read and the right times. It used to show only what was among the last 40 jobs of the whole installation.
- **Projects** remembers your search, filters and order when you go back, and its buttons fit on a phone.
- **Generation:** the keys for deleting, playing and moving act only in the list, never behind an open window. **Undo** says what it takes back and asks before anything larger than one split or merge.
- **Speakers & delivery** notices when the speech plan was prepared again, and keeps text you have not saved. Voices are found by accent or description.
- **A project can be renamed while it is being worked on.** The new name was refused whenever something else in the project had changed in the meantime.
- **Names are found however they are typed**: with accents as one letter or two, and "Straße" with "strasse".
- Waveforms and short previews no longer wait for another project's narration.

### Assistants and scripts

- An assistant is told at once when a PDF has no text to clean, and what to do about it.
- An assistant finds the work on several languages that is running in a project, and can read a long list of pronunciations to its end.

## [0.23.2](https://github.com/lukaszliniewicz/Pandrator/releases/tag/v.0.23.2)

### Updating

- **Versions.** Pandrator 0.23.2, Manager 0.9.45 and MCP 0.9.18.
- **The database** does not change if you come from 0.23.1.
- **An assistant that is connected already** goes on working. Start it anew after the update, so that it reads the new list of tools.

### Assistants and scripts

- **Settings, AI assistants** shows how to connect Claude Code, Codex, Claude Desktop and others: one line to copy, without a key, and the page says when the assistant has called for the first time. The folders that assistants may read are chosen there too.
- **What an assistant left unfinished is shown in the project**, with how far it came and when it was last heard, and can be ended there. Such work no longer makes a language say "in progress" for ever: after a day without a sign of life it counts as left.
- **Your open page shows what an assistant changes**, and what you change in another tab, within a few seconds. Until now it showed the old state, and the next save was refused.
- **Fewer tools, and each says what it does.** 241 tools have become 211: claiming, ending and listing work is one tool for all kinds of work. The guides that assistants read begin with the way from the book or film to the finished file. Your client asks you before an assistant deletes something or spends money, and no longer asks when it only looks. An assistant that still uses an old name is told the new one.
- **A long text file comes to the assistant in parts.** A whole book as `.txt` was one piece that no model could answer when it was prepared for speech; now it goes paragraph by paragraph, and everything between them stays as it was.
- An export that an assistant plans no longer switches off the subtitles you have set in the project.
- **Several assistants work side by side.** Until now one long request of one of them, such as a transcription, held up all the others. Each single request is quicker too.
- When Pandrator cannot be reached, an assistant is told at once that nothing was sent, instead of asking for ten seconds what became of it.
- An assistant keeps track of a job when one answer about it gets lost, and a speech service that takes minutes to start is reported as still starting, not as a failure.
- **Why did it fail?** An assistant that looks into a job now gets the last lines of its log instead of the first fifty, without repetitions and without a page of Python. The full log, with the traceback, is still there on request.
- An assistant that follows a long job waits up to 45 seconds with one question, 25 until now.
- A recording edit whose rendering failed can be rendered again when the assistant follows the suggested step; until now that step gave back the failed job for a day. The same holds for a proposal that failed, and an assistant can now extend its time on a long recording more than once.
- **Assistants no longer see hidden files and folders** in the folders you have approved, such as the places where programs keep keys and settings. To use one, approve that folder itself.
- **Shorter answers.** What an assistant asks for without details used to fill its memory: which voices there are and what they can do took 50,000 tokens, the list of audio.cpp models 49,000. Both answer with a summary of a few thousand at most now, and with everything about the one service or model it names. A list that was cut says so and where it goes on, which many did not, so assistants took them for everything. An export plan says what runs, with which settings and at what cost.
- **Translating or correcting captions with an assistant costs less**: forty captions arrive as 1,000 tokens, down from 1,400, and the instructions describe the form in which they come. For cleaning a book, the assistant is told what each of its 17 ways to look into the text can be asked, and which of its questions were not understood.
- **An assistant learns at once that you changed the text it is working on.** Until now it worked to the end, and only then was all of it refused. Giving a book another name while an assistant cleans it no longer counts as a change.
- When the disk was full or the database busy at the end of such work, one more call writes the result. Assistants were sent in a circle until now.
- An export that an assistant plans without naming its kind uses the one set in the project.
- **Large files come and go completely with an assistant.** Importing a long film goes on after the answer and says how far it is; until now it gave up after 45 seconds of putting the file together, and a second attempt sent everything again. An interrupted download goes on, a newer export with the same name is no longer mixed with it, and a file that has the name already stays: the new one gets another.
- **An assistant can be given only the tools for its work**, with `--toolsets`, or only those that change nothing, with `--read-only`. A client that reads every tool before the first word then reads two fifths less; the configuration that Pandrator writes for OpenCode does this by itself.
- **`pandrator-mcp doctor` finds what is really wrong**: a worker that does not run, the tools that an older Pandrator cannot serve, an emergency access that does not work, and an access that ends within a week. A tool that asks an older Pandrator for something it does not know says so, instead of "not found".
- **An assistant finds a passage by its words.** To correct one sentence it had to read the whole book, up to 400,000 tokens. It now gets just the passages with these words, also when a number is spoken differently from how it is written, and is offered to voice only what it changed.
- An assistant that looks for a file finds the newest recording also in a large home folder.
- **Giving an assistant access to the Manager** of a Pandrator on a server works, and the page says in words what the assistant may do. Uninstalling is not part of it.
- What an assistant looks at in the Manager no longer fills the list of activity.
- A recording that was paused for a correction goes on as the work of the person who began it.

### Other improvements

- **Your account**, under Settings, lists the assistants and tokens that can use Pandrator as you, with their last use, and lets you withdraw each of them. You can change your password there; until now only a link from an Administrator did that. An Administrator can sign an account out everywhere.
- **Many open tabs no longer slow Pandrator down.** Each one held a part of the server for itself, so that a dozen tabs, or people, made everything wait for up to 25 seconds.
- **A narration with several voices speaks the words of your pronunciation dictionary.** Until now it stopped at the first passage that had one of them, with "Spoken text changed after the cast was frozen". The same happened when you changed a voice after adding a pronunciation.
- The settings of **Transcribe** say again which model files are there and which will be fetched; the check had been refused with "Could not check model files".
- **Speakers keep their numbers in long recordings with MOSS.** After every two minutes it began to count afresh, so that about a third of the words had the wrong speaker. **Tell speakers apart** also works better with Whisper, Parakeet and Qwen: a newer model (NVIDIA Nemotron, 107 MB, fetched once) catches more changes of speaker. It knows up to eight people; for more, up to twenty, there is a choice of its own.
- **MAI-Transcribe-2 costs $0.54 an hour since 1 January**: the $0.10 that Microsoft asked at first have ended, and the estimate says so.
- **Gateways and your own servers** that list models of many makers (`anthropic/claude-…`, `openai/gpt-oss-20b`) work with a connection of your own. Such names went out shortened, or in the format of that maker, and the request failed.
- **Check files**, on the page with your projects, says which files are gone or changed. It was called "Reindex" and gave only a number.
- `pandrator --server … workflow run` keeps a finished translation or correction like the same command on this computer. It could pay for them again. `session list --include-trashed` and `artifact list --limit` work there too.
- Clients of the API get an explanation when they send an empty value or an unknown kind of project, not a server error, and the documented choices include "auto" where it is the default.
- **A misspelt setting is noticed.** An assistant or a script that wrote `sentence_silence` was told it had worked, and nothing happened. The answer now names what Pandrator does not know and what was probably meant, and a value of the wrong kind or out of range is refused. Project settings and defaults are checked in the same way.
- Searching projects through the API or an assistant finds Łódź when you write łódź.
- Copying a stage of a project with a very long name works.

## [0.23.1](https://github.com/lukaszliniewicz/Pandrator/releases/tag/v.0.23.1)

### Updating

- **Versions.** Pandrator 0.23.1 and Manager 0.9.44. MCP 0.9.17 is unchanged.
- **The database** changes at the first start: large copies in it are stored compressed from then on. 0.23.0 and older cannot open the data folder afterwards.

### Backup

- **The whole library can be backed up and restored** in the settings, also to move to another computer. The backup goes into a folder you choose, while you go on working, and the next one copies only what is new. Exports and other things that can be made again can be left out; API keys are only in it if you ask for it.
- A restore checks every file before it changes anything. The restored library is there after the next start, and the present one is kept beside it until you delete it. The commands `pandrator library backup` and `pandrator library restore` do the same.

### Disk space

- **Every project says how much space it takes,** and the list can be sorted by it. Open a project's files to see what the space goes to, and clear what Pandrator can make again: mixed soundtracks, previews and joined narration.
- **Mixed soundtracks** of film exports, about 1 GB for an hour of film, stayed in the project for good and were shown nowhere. Now each project keeps the last two for each way of mixing, for a week. Previews of projects that nobody has changed for a while go too.
- **Comparison recordings** made by an assistant appear on the Output page and can be removed there.
- **The database** takes far less room. Copies of settings, passages and captions that runs, jobs and exports keep are stored compressed, and it grows more slowly. What is there already is packed in the background, a few minutes a day. The database is upgraded, and an older version cannot open it afterwards.
- **The database file can be made smaller**: deleting never gave the room back to the disk. When more than a fifth of the file is unused, the settings page offers under **Disk space** to make it smaller at the next start.
- **What an interrupted export, assembly or copy leaves behind** is removed: these folders could hold gigabytes each. Pandrator tidies up once a day, also when it runs for months.
- **Timing repairs that were not accepted** no longer fill the library: a film can have hundreds of attempts, each with a copy of all its passages. Their outcome stays in the history; their recordings go after the time you set under **Disk space** in the settings.
- **Recordings in the source library can be deleted for good.** Moving one to the trash only hid it, and its file stayed for ever, also after the project was deleted. A trashed source now has **Delete permanently**, and the dialog that deletes a project lists the sources only that project uses, so that they can go with it.
- **A project with several languages** can be deleted completely: its source goes when the last language has gone.
- If the trash empties itself, that now includes sources that are moved there from now on.
- **A deleted voice** leaves nothing behind: its recordings, transcripts and the raw uploads go with it. What earlier versions left is removed too.
- **Discarded sounds and music**, up to 100 MB each, are deleted within the hour. A sound that any version of a project's sounds uses stays.
- **Assistants' plans** are deleted a month after they ran, and after a day if nobody confirmed them: each holds the whole work it describes, and 800 of them took 330 MB in one library. Sign-ins, visits through links and tokens that ended more than a month ago go too, as do the pieces of waveform the recording editor draws.
- **Editing a recording** stored all captions again with every moved cut, about 2 MB for a two-hour recording. They are stored once now. Saving also answers in half the time, and holds everybody else up for less than a tenth of a second instead of a whole one.
- **Old versions** go by themselves: every update left the whole version before it, 2 to 3 GB of Pandrator each time, and a speech model you removed gave its room back only when the engine was uninstalled. A removed model now frees its space at once; the previous Pandrator stays for a day. Old downloads, what interrupted installations left and endless logs go too.
- **Transcriptions** no longer leave their working sound in the project, about 115 MB for each hour of recording and as much again with separated voices. What earlier versions left goes after a week.

### Work that was interrupted

- **Stopping, restarting or updating Pandrator** no longer breaks off a narration. It pauses at the end of the passage that is being spoken, and goes on by itself after a restart or an update. After a stop you go on with it when you like. The Manager names the work in progress first, and says what would have to be started again, for example an export.
- **Preparing a long speech plan** goes on after an interruption instead of starting, and costing, anew. Only passages whose text, voice notes, model or mode changed are planned again.
- **A speech or sound model** of several gigabytes that Pandrator downloads goes on after a broken connection, a stop or a restart, instead of starting again. Whether the disk has room for it is said before the first byte.
- **A long song on the processor** may take longer than an hour: it was ended after 60 minutes, and nothing could change that.
- **Pandrator is not updated while a restored library waits** for the next start: restart it first.
- **The ZIP of a project's languages** can be prepared again after a failure or a stop, without reloading the page. The project's Languages page lists its ZIPs with their size, to download or delete; nothing could delete them before. While a ZIP is made, the page no longer reads all exports again every few seconds.
- **Copying a project to a workspace**: closing the window no longer loses sight of the copy, and opening it again shows how far it is. The list of jobs has a button that opens the finished copy. A large project is checked before anything is written, so other work waits less than half as long, and dubs with cloned voices no longer take longer and longer to check.
- **A full disk no longer costs money**: an assistant's plan that had to wait for space translated and spoke everything again every minute. It now goes on with the stage it had reached, also after Pandrator was restarted in the middle.
- **An export that waits for space** has published nothing yet, so trying again leaves no second copies of the captions.
- The progress bar counts stages that were already done.
- **A transcription is saved in one step**: if something fails at the end, nothing half finished is left, and the end of a two-hour film no longer stands still while its words are matched with the captions.

### Costs

- **Transcription by a cloud service** appears among the costs of a project, estimated from the published price.

### Sounds and music

- **A removed sound** can be put back with one press.
- Discarding several takes in the sound workshop asks first.

### Videos

- **Previews of long videos** finish: they are no longer stopped after half an hour, and a film of four hours fits into the largest file. A sound preview that failed names the reason, for example a full disk.

## [0.23.0](https://github.com/lukaszliniewicz/Pandrator/releases/tag/v.0.23.0)

### Updating

- **Versions.** Pandrator 0.23.0 and MCP 0.9.17. Manager 0.9.43 is unchanged.
- **The database** gets new indexes at the first start. 0.22 and older cannot open the data folder afterwards.

### Long books and films

- **While a recording runs,** pages read again only what has changed. The overview, the languages page and the speech directions no longer load everything about once a second, and the directions can be read during a recording.
- **Searching a long book** and opening the Generate dialog are much faster. Splitting and merging send only what changed.
- **Changing the voice** of many passages at once, and undoing it, takes a fraction of the time: 40 passages in one second instead of nine.
- **Preparing speech** for a long project, planning a workflow and cleaning a book with an assistant no longer keep others from saving.
- **The list of recording runs** stays complete after many small corrections.
- **Deleting a project** for good no longer holds up everybody else. In a library of 85,000 files the question before it took 50 seconds and takes 2, and others could not save for up to 39 seconds and wait 2 at most.
- **Subtitles of long films** are saved in about half the time after a correction, and changes to many captions at once take much less work.
- **Branching a film project** and replacing a source read the files first, so others can save meanwhile.
- **Exporting a long audiobook** keeps the timings it has worked out when it is stopped, and the next export goes on from there. The bar moves while a recording is transcribed in parts and while a preview is made.
- **Older recording runs** are read when you ask for them, and what a run was made with when you choose it.
- **The buttons of a passage** stay where they are when its sounds arrive.
- **The files of a project** load in parts, with sources and exports first. Thousands of single recordings no longer hide them.
- **Lists and previews** keep answering while Pandrator is writing.
- **Voices and speech models** are listed and searched with far less work, and a list that changes while you page through it starts again with a note.

### Voices

- **Recording a voice in the browser:** a microphone that cannot be used says why beside its button. In Firefox, pressing the button right after the page had opened could do nothing.

### From another computer

- **Pages and answers are compressed** for everybody who reaches Pandrator over a network or a tunnel, and a project opens with half as many files. A project's overview needs a third of the data.
- **The audit log** records what people did and what was refused, no longer every page they looked at. With 10,000 entries it now reaches back much further.

### Costs

- **Web research** sends only the 40 newest earlier findings with each paid request.

### Assistants and scripts

- The list of tools an assistant reads is a sixth shorter.
- The description of the API names every parameter, and every request that needs the current revision in `If-Match`.

### For developers

- The server's modules lie in folders by subject, all Python code has one format, and this file replaces the separate release files. `CONTRIBUTING.md` says where things are.

## [0.22.4](https://github.com/lukaszliniewicz/Pandrator/releases/tag/v.0.22.4)

- **Whisper** no longer repeats a sentence again and again in a long recording. It hears pieces of at most 28 seconds, cut at the pauses. In half an hour of lectures, 2.5 of 100 words were wrong instead of 15.
- **Parakeet** is cut at pauses of 1.5 seconds, hears at most two minutes at once and finds the ends of sentences better.
- **Minimum silence, Maximum speech and Forced chunk size** decide where a recording is cut for both. Before, some of them had no effect.
- These pieces need **Voice activity detection**, which is on unless you switched it off.

## [0.22.3](https://github.com/lukaszliniewicz/Pandrator/releases/tag/v.0.22.3)

### Updating

- **Versions.** Pandrator 0.22.3 and MCP 0.9.16. Manager 0.9.43 is unchanged, and so is the database.
- **XTTS settings** you changed earlier now take effect. If you did not hear a difference then, check them.
- **Shared installations.** Other accounts can use a model or speech server on that computer or in its network, such as Ollama, only at an address that an administrator allowed. This holds for addresses entered before as well. For the owner nothing changes.

### Voices and speech

- **XTTS settings** reach the model wherever you set them. A speed that a model does not know is left out with a note instead of failing the voiceover. ElevenLabs speeds go from 0.7 to 1.2.
- **The voice you chose** is used by the automatic workflow too. It took the voice library's present state instead of the copy your project keeps.
- **A damaged voice recording** is reported as one, preparing a voice can be cancelled at once, and a cloned Qwen voice that the server lost is named.
- **Long passages** no longer stop a voiceover when their spoken form grows past the chosen length.
- **Speech markup** in a text is refused before any paid request.
- **On Windows,** listening to a voice while a recording runs with audio.cpp waits its turn. It could fail with "Permission denied", in the recording too.

### Voice conversion (RVC)

- The project's own switch works: every new recording is converted.
- Pandrator asks the service first and stops if it is not there or no longer has the model. Before, a whole book could keep its old voice and count as converted.
- A recording that already has the chosen voice is not converted again.
- The recordings you chose are converted, passages with several voices too, and a paused conversion goes on converting.

### Sounds and music

- Loud speech with loud music is no longer distorted. New music under speech starts 12 dB lower.
- Music that is longer than the recording ends with it and fades out.
- The panel says why sounds are not in a recording, and when a new mix failed while the earlier one is still there. A sound that lost its place gets a new one with **Place again**.

### Exports

- **Your current recordings** comes first on the Output page: the recording you chose for each passage, whichever run made it. Recording edits can be exported this way too.

### Large files

- An upload that was interrupted goes on where it stopped: choose the same file again within a day. A part that fails is sent again by itself.
- **Stop upload** ends an upload and removes what was sent. Too little room on the disk is said before it starts.
- XTTS models can be uploaded in the browser. Their files were larger than Pandrator accepted.
- Project bundles of more than 1 GB can be imported.

### Working together

- **Project links.** A guest with a "Manage project" link can make recordings with the voices you chose, from the upload to the finished file. The services, the models and the library of voices stay yours: a guest works with those of the project, sees them as chosen by its owner and cannot download the recordings behind a voice. The project itself can no longer be moved to the trash through a link. The list of links says which ones still work, and why others do not.
- **Copies in a shared workspace.** Projects whose recording was attached or changed can be copied, reviewed pronunciations go with them, and a copy waits until there is enough room on the disk.
- **Folders and programs of the computer** are shown only to its owner.
- **Permanent deletion** also removes corrections sent through review links and the text kept by earlier copies. It no longer fails because of an assistant's unfinished work. Voice previews go after 30 days unless a voice was made of them.

### Where your text goes

- A plan names every service that will get your text, step by step, with its address. It asks before anything goes to a service outside your own network. A model on your own computer is no longer called an unresolved provider. Web research is named as well: the service that gets the search terms, and the model that reads the text for them.
- The check of a caption with another recogniser says why it failed.
- An EPUB that unpacks to an enormous size is refused instead of filling the memory.

### Assistants (MCP 0.9.16)

- When Pandrator refuses something, the assistant is told why. A wrong argument is named, with what the tool takes.
- After a finished step the assistant is offered a next step that works.
- Lists of passages and voices are shorter by default. `view="full"` gives everything.
- Choosing another recording answers with the one that was chosen.
- Subtitles of long films can be read and corrected in parts, and answers about them are much smaller.
- Find and replace takes plain text, such as "Dr." or "C++", unless a pattern is asked for.
- A subtitle file imported over an existing one replaces it as a new version.

## [0.22.2](https://github.com/lukaszliniewicz/Pandrator/releases/tag/v.0.22.2)

### Updating

- **Versions.** Pandrator 0.22.2 and MCP 0.9.15. Manager 0.9.43 is unchanged, and so is the database.
- **Books you have cleaned** stay as they are. Clean one again if chapters were missing or paragraphs were cut.
- **Recordings** stay usable. Where the words of a passage have changed since it was recorded, the recording is marked and you decide.

### Reading books and texts

- **What was left out.** Every cleaning keeps a list of the passages it left out of the narration (contents, notes, publishing details), with the reason and the place. One click puts a passage back, and you can take that back too.
- **Run cleaning** does what its two buttons say: by the settings, or with a language model. Before, it always asked a language model, also when that was switched off, and hid why it failed.
- **PDF.** Paragraphs are no longer cut at years, initials, notes and page breaks. Words divided at the end of a line are joined in Cyrillic and Greek too.
- **Chapters** are found by one set of rules in PDFs, EPUB 3 books and plain text, also when their numbers are written as words, and in Chinese and Japanese. The first paragraph of a chapter is read even where the book gives the chapter its name only in the table of contents.
- **EPUB.** Title, author, language and cover are taken from the book unless you wrote your own.
- **WebP covers** work on Windows too. An export with one was refused there.
- **Chapter names** appear as the book writes them. An export after renaming a project has the new title.
- **Encodings.** Text and subtitle files in older encodings of seventeen languages can be imported. A file with a few damaged characters is read and says how many; one that cannot be read is refused when you upload it.

### Preparing speech

- **Both Generate buttons** use the same words: your pronunciations and "optimise while generating" are followed on the Generation page as well.
- **Text settings that changed** after the blocks were made are pointed out before anything is recorded, and edited blocks are never cut again without asking.
- **Sentences** end where they end in Hindi, Arabic, Urdu, Armenian, Ethiopic, Burmese and Khmer. XTTS gets shorter blocks in Japanese, Chinese, Korean, Russian, Arabic and Hindi, so that it speaks them whole.
- **A plan you have reviewed** is never prepared again by itself.
- **Headings** cannot be merged into the text by mistake.
- **Voices of another language.** Before dubbing into a new language Pandrator asks for a voice, and the list of voices opens on voices that exist.

### Recording

- **One passage that fails** is marked with the reason that the speech service gave, and the rest of the book goes on. It can be tried again, changed or left out.
- **A new recording that fails** leaves the one before in place and says so.
- **A corrected pronunciation** offers exactly the passages with that word again.
- **Recordings that say an older text** are marked, on the Generation page and before an export.
- **A computer that sleeps** no longer fails the job it was working on.
- **An interrupted voiceover** goes on where it stopped and records only what is missing. If you have chosen another voice since, the earlier passages are recorded again with it, and Pandrator says how many before it starts. Passages you recorded differently on purpose stay.
- **A held or stopped job** no longer keeps other projects waiting, and Pause works while a speech service is not answering. A cancelled or failed attempt is shown as what it is.
- **Long audiobooks** of more than 12 hours can be assembled in every compressed format.
- **Notifications.** The title of the browser tab shows the progress of long work, and Pandrator can tell you when it has ended or failed.

### Subtitles

- **Japanese and Chinese captions** are exported without added spaces and can be split at their sentences.
- **An export of subtitles** records no speech.

### Assistants (MCP 0.9.15)

- A plan is carried out with the settings it was made with, and only once.
- The passages left out of a narration can be listed and put back.

## [0.22.1](https://github.com/lukaszliniewicz/Pandrator/releases/tag/v.0.22.1)

### Updating

- **Versions.** Pandrator 0.22.1, Manager 0.9.43 and MCP 0.9.14. The database does not change.
- **Transcribe again** a recording whose sound starts late or has gaps, if its captions were out of step: the new transcript carries the right times.
- **Speaker labels** that Whisper, Parakeet or Qwen gave in earlier versions were not reliable. Transcribe again where they matter.

### Video and sound

- **Captions, waveform and dub stay in step** when the sound of a recording starts later than its picture or has gaps, and long dubs no longer drift ahead of the picture.
- **Edited recordings with hundreds of cuts** keep their captions in step, and can be rendered on Windows.
- **Export** takes videos of any size, 10-bit video on NVIDIA and AMD cards, and folders with an apostrophe in their name. Subtitle tracks carry their right language.
- **Exported files** keep the letters of the project's name. The audio format you chose is used.
- **Files your browser cannot play**, AVI for example, get a playable preview in the recording editor.
- **A finished edit** can be played and downloaded where it was made. Asking for a new proposal no longer marks the finished video and its translations as out of date, and an edit that waits for an assistant can be cancelled.
- **Links.** Videos keep their full title, playlists are refused at once, and failed downloads leave nothing behind.

### Transcription

- **Speaker recognition** with Whisper, Parakeet and Qwen tells voices apart.
- **More files and languages**: `.ts`, `.mpg`, `.wma` and similar formats, Norwegian and Filipino. Pandrator says when a recording is not in the language it was transcribed in.
- **Cloud transcription** repeats a part that failed, stops when you cancel, notes the language it heard, and no longer waits for the graphics card.
- **Chinese and Japanese captions** follow the words, and recordings can be cut inside a caption.
- **Quick Transcribe** says why it failed.

### Subtitles, translation and dubbing

- **The subtitle editor marks captions** that are too fast to read, too long or too short, and an export says how many there are.
- **Undo** covers checkboxes and earlier steps. If somebody saved first, your changes are kept beside the newer version.
- **A translation opens beside its source.** WebVTT captions, from YouTube for example, are imported without their markup, and a file in an old encoding gets a clear message.
- **Translation uses the input chosen on its card.** Switching the glossary off, or removing a term, takes effect in the next translation.
- **DeepL** handles long files in Cyrillic, Greek and Asian scripts, and continues where it stopped.
- **Recordings without speaker labels** are translated in whole sentences, and subtitles without punctuation, in Thai or Chinese for example, can be turned into speech.
- **Generating several languages** makes only the missing or changed recordings, and tells you how many before it starts.

### Working in Pandrator

- **Go straight to a passage** of a long book by its number, find words in it, and let the page follow the voice. The list stays where you are after you choose a take, split or search.
- **Settings dialogs store only what you changed**, and closing one by accident asks before your changes are lost.
- **The new-project dialog** keeps the choices for subtitles and sound, and says what a project cannot use.
- **Text cleaning, audio checks and recording jobs** update by themselves and recover after a short interruption. A button pressed again does the work again.
- **The run history** stays complete after many single passages were made anew.
- **Moving a project to the trash** can be undone at once.
- **Refusals** name the field and the reason. Messages say project instead of session and link to the setting they mean.
- **Scanned PDFs** with JPEG 2000 or JBIG2 pictures can be seen in the PDF editor. If Calibre is needed for a DOCX or MOBI file, Pandrator says so.
- **People who open a project through a link** can play, download and keep reading.

### Looks

- **The light theme is neutral**: white and grey. Fields look like fields on every page, and errors are red.
- **The status bar** appears only when something is running, playing or has failed, and no longer covers buttons.
