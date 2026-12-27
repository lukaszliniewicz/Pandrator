[![Download for Windows (.exe)](https://img.shields.io/badge/Download_for_Windows-.exe-2563eb?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.21.1/PandratorManager-0.9.39-windows-x86_64.exe) [![Download for Linux (.AppImage)](https://img.shields.io/badge/Download_for_Linux-.AppImage-168572?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.21.1/PandratorManager-0.9.39-x86_64.AppImage)

# Pandrator 0.21.1

**Books keep their text, Claude works again, and your changes stay where you made them.**

I went through the whole of 0.21.0 looking for faults. This release has the ones that lose work, stop it, or give the wrong result.

- **Books keep their text.** Cleaning an EPUB removed paragraphs that begin with "London" or "New York" or mention an ISBN, and sometimes introductions. Cleaning a PDF could remove a whole page because of its copyright line. Both leave them alone now, and a language model that cleans a source can no longer take out most of it. **If an audiobook lacks a passage, clean the source again.**
- **Notes and headings.** Numbers of notes in EPUBs are no longer read aloud, and a note follows the sentence it belongs to. Words in capitals with accents (ZAŁATWIONE, L'ÉTRANGER) are read whole, lines wrapped by hand are read as sentences, and the ornament between two scenes is silent.
- **Claude works again** with an Anthropic key for translation, correction, cleaning and speech optimisation. Every request had failed. Claude Opus 5.6 is available only to accounts that let Anthropic keep requests for 30 days.
- **The first narration works.** A new project uses the speech model you have installed, where it used to ask for one that was not there.
- **Your changes stay.** Preparing again keeps your cuts in a recording, saving the output page keeps a project's silences and fades, and a later step no longer transcribes over captions you corrected. When the Generation page refuses an edit, you can try again or drop it. Enter in Find goes to the next match, where a second press used to delete the found words.
- **The PDF editor** crops and covers exactly what you mark. It had measured from the opposite edge of the page. **Check PDFs that you edited with earlier versions.**
- **Sounds and music** keep their place when you correct a word or choose another speech plan, and an audiobook with sounds can be exported as M4B.
- **Videos** with only a voiceover keep their full length, and a mix no longer cuts speech that goes on after the original sound.
- **From another computer on your network** without HTTPS, Pandrator can create projects, generate speech and save again.
- **Installing, updating and removing.** The Manager installs the released version, where it used to take the newest state of the project. Kokoro installs on a Linux computer that has no compiler. A removal keeps voices you recorded and models you trained with the old desktop version, never deletes an export you asked for, and is not disturbed when Pandrator is opened meanwhile.
- **Security.** Two of the corrections matter to people who share an installation: some requests did not check an account's rights to a project, and some speech options could name files on the server. If others have accounts on your Pandrator, or it can be reached from outside, please update. An installation that only you use is not affected by the first.
- **Updating.** Update Pandrator on the Manager's **Maintenance** page with **Review update**. Updating the Manager itself from inside the program fails with 0.9.39, which puts the old version back by itself; [0.21.2](release-notes-0.21.2.md) corrects that. The database does not change.

[Detailed changes](https://github.com/lukaszliniewicz/Pandrator/blob/v.0.21.1/docs/release-changes-0.21.1.md).

Includes **Pandrator 0.21.1**, **MCP 0.9.11**, and **Manager 0.9.39**. Use the Windows or Linux Manager download to install or update; the Windows launcher is unsigned. `SHA256SUMS` covers release assets. GitHub's source archives are intended for developers.
