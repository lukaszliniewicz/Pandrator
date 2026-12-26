[![Download for Windows (.exe)](https://img.shields.io/badge/Download_for_Windows-.exe-2563eb?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.21.0/PandratorManager-0.9.38-windows-x86_64.exe) [![Download for Linux (.AppImage)](https://img.shields.io/badge/Download_for_Linux-.AppImage-168572?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.21.0/PandratorManager-0.9.38-x86_64.AppImage)

# Pandrator 0.21.0

**See which voice models suit your computer, lose less when something fails, and bring in a translation you have already approved.**

- **Which models run well here.** The Manager and Pandrator list the speech models by what your computer can do with them: those that run well first, then the slow ones, and those that do not fit folded away with the reason. The verdicts come from my measurements of more than 60 models on an RTX 3090, scaled to your graphics card and its memory. You can narrow the list by language and by the kind of voice.
- **A Manager that tells you what is going on.** It shows which file it is downloading and how much is left, says whether a newer Pandrator or Manager exists, and explains a failure in a sentence. A dropped connection is tried again, and models that had arrived are kept for the next attempt. Too little disk space is noticed before the start.
- **Installing Kokoro and other engines on a slow connection.** The Manager's page no longer stands still while an engine downloads its packages, does not give up while they still arrive, and offers the log and another try when it fails. Pandrator's packages stay in the folder you chose instead of filling drive C:.
- **Preparing a first text** shows that a model of 556 MB is being downloaded, and can be cancelled at any time.
- **Speech fails less.** A passage that cannot be read is no longer sent ten times over. OuteTTS no longer reads the end of a long voice recording aloud before every passage: Pandrator asks for one of about ten seconds. Supertonic copes with every kind of quotation mark, and a full graphics card gets another try after the models are unloaded.
- **Music, voice separation and word timing on Linux with an NVIDIA card.** They failed there because audio.cpp's CUDA download lacks its command-line program. The Manager now installs one from another build.
- **New models.** Phonon 40M reads fifteen languages and needs about 0.1 GB for each model. YuE2-RS-FTW-4.6B v2 makes songs. Both are for non-commercial use.
- **An approved translation can be imported as a file.** Its text, times and line breaks stay as they are, exports included. It is linked to the source captions, and you see which of them have no partner.
- **Finished dubs no longer reach full scale,** which could crackle on some players. They come out about 1 dB quieter.
- **Short work goes first.** Preparing narration or voicing a few passages again no longer waits behind an export or another long job.
- **Assistants lose fewer answers.** When a connection drops, the assistant asks Pandrator what became of its request. It can change a setting in all languages of a translation project at once, and gets a short list of the doubtful places in a speech plan.
- **Updating.** Open the Manager's **Maintenance** page and use **Review update** there, first for the Manager and then for Pandrator, or download Manager 0.9.38 with the links above and run it over the old one. On Linux with an NVIDIA card, update audio.cpp too. **The first start changes the database, after which 0.20.8 and older cannot open the data folder.** Pandrator makes a backup before it does so, which can take some minutes with a large library.

[Detailed changes](https://github.com/lukaszliniewicz/Pandrator/blob/v.0.21.0/docs/release-changes-0.21.0.md).

Includes **Pandrator 0.21.0**, **MCP 0.9.10**, and **Manager 0.9.38**. Use the Windows or Linux Manager download to install or update; the Windows launcher is unsigned. `SHA256SUMS` covers release assets. GitHub's source archives are intended for developers.
