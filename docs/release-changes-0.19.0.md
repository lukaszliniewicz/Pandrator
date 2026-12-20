# Pandrator 0.19.0 changes

Changes since [0.18.3](release-notes-0.18.3.md). Workers keep their jobs on a busy machine, Azure Speech MAI-Transcribe-2.5 joins the speech recognition engines, four voiceover faults are fixed, and audiobook assembly gains optional trailing breath removal and a much faster path with fades.

## Updating

- **No database changes.** Pandrator 0.18.3 can open the library again if you go back. It does not know MAI-Transcribe-2.5: a connection to it does not work there, and a project holding its subtitle evidence cannot be copied. Keep a backup from before the update if you may want to go back.
- **The Manager is unchanged** (0.9.34). **MCP 0.9.4** adds MAI-Transcribe-2.5 to the subtitle evidence engines.

## Jobs

- **A busy computer no longer makes a healthy worker lose its job.** A worker renews its job's lease every five seconds by writing to the database; when another write held the database for about half a minute, or the worker itself was starved of CPU, the job was failed as if its worker had stopped, often an assembly or a mux after all the speech was done. A worker now keeps a small record beside the database that shows it is still running, and its job is kept for up to five minutes without a renewal. A job whose worker has really stopped is still failed, or retried, after 30 seconds.
- **The record names one running process.** It counts only for a process that is still the one that wrote it: not one that has exited and is waiting to be reaped, and not one that got the same process id after a restart. A clock step, as after a resume from suspend, does not disprove it.
- **A worker restarted under the same name**, as the Manager does, frees the jobs and services its previous process held instead of waiting for them, and claims nothing until it has. Another live process under the same name keeps its jobs.
- **A stop request lands at once** when it arrives while the worker is deferring its job for storage space or a busy service.
- **When the worker running a replacement for some blocks stops**, the run it paused continues, as it does when the replacement fails; it used to stay paused.
- **The worker process copies the database's write-ahead log in the background**, as the server does, so its own writes no longer pause for it.
- **A finished job keeps its last log lines** when another write happens at the same moment, including the job's own heartbeat. They were saved in one attempt that gave up at once if the database was busy, so a job's activity could show none of its logs. They now wait up to half a second for the database; the job's completion, saved right after, already waited for it.

## Speech recognition

- **Azure Speech MAI-Transcribe-2.5** is available for transcription and subtitle evidence, with native word timings and 65 languages. See [Quick transcription](reference/quick-transcription.md#azure-speech-mai-transcribe-25) for setup and how to reuse an existing Azure Speech connection.
- **Quick transcription uses the transcript style saved on an Azure MAI connection.** The built-in default used to replace it, so a connection set to Verbatim still produced a cleaned-up transcript. A connection's settings now rank as they do in a project's own runs.
- **Azure MAI requests accept the compact and legacy language codes** the language list already accepted, such as `ptBR`, `zhcn` and `iw`. They used to fail with an unsupported-language error, on MAI-Transcribe-1.5 and 2 as well. Tags such as `ca-ES-valencia` and `fil-PH` now reach the supported language instead of being left to detection.

## Voiceover

- **A voiceover whose speech was planned from an edited recording exports over that edit's render** even when the project has no media-edit plan of its own, as after a copy that left the media behind. If the render is missing, a video export, or an audio export that keeps or mixes the original sound, refuses instead of using the uncut recording, which had put speech timed to a 1:25 edit over the 1:56 original. A **Voiceover only** audio export, which uses neither, still goes ahead.
- **Early-finish repair runs after the first generation** from the Generate button (**Refresh changed audio**) and after **Continue unfinished audio** before any block has audio. Those starts render every block but named each one, which repair took for a partial selection, so repair was skipped while the run history said it would run. A run that keeps earlier audio for some blocks, or renders blocks picked by hand, is still partial and gets no repair, and the history now says so. So does a translation branch's dub refresh, which renders against the plan its preview showed. A timing repair asked for after a regroup is shown as a repair, not as "Combining passages".
- **A voiceover project with corrected subtitles can export before any speech is generated.** Its output defaults named the corrected track as a selection of its own, which no export accepts, so the export was refused with "subtitle_selection must be auto, source, translation, or dual". The corrected track is now the source selection, as the export screen already treated it.
- **Editing the spoken text of a single block marks the finished assembly out of date**, as a batch edit already did, so an export can no longer pick up audio that does not match the text.

## Audiobooks and text preparation

- **Remove trailing breaths in audiobooks** is a new audio setting, off by default. When a book is assembled it softens a short, isolated inhale after speech at the end of a selected take, with short ramps; it removes no frames and does not change the saved takes. Only the last voice in a take is eligible, uncertain cases are skipped, and directed vocal events are protected. Existing runs can be reassembled without generating speech again, and the job summary lists the ranges it softened. The getting-started guide explains how to check the result and undo it.
- **Assembling with fades no longer starts FFmpeg for every block.** A block whose WAV already has the output's sample rate and channels is faded while it is copied, with the same sample positions as before: 5,000 blocks took 0.6 seconds instead of 223. Silence detection for dubbing and export bundles with compressed media are faster too, and the audio and bundle contents are unchanged.
- **A paragraph's trailing comma, semicolon or colon becomes the full stop** instead of getting one after it, so `Dear Father,` is no longer read as `Dear Father,.`. A paragraph cut off with a dash keeps it with nothing added, and in Greek a trailing `;`, the question mark, is kept.
- **Long texts prepared in parallel are split only at paragraph breaks**, so a paragraph no longer comes out as two blocks with a paragraph pause in the middle.

## Subtitle Review

- **Typing keeps up on large reviews.** Each key press copied and serialised the whole review several times; on a 5,000-cue review a key press now takes about 50 ms instead of about 300. Undo still steps back one key press at a time, and the voice pickers are faster too.
- **Reusing an earlier audio-model check no longer fails on Windows** when the data folder's path is long: its files have shorter names that fit the path limit Pandrator checks the data folder against.

Thanks to Patrick Nadeau (@ValtorX), who contributed the trailing breath removal (#200), the faster assembly (#191), the Subtitle Review typing speed-up (#194), the shorter evidence paths (#190) and both text preparation fixes (#184, #185).
