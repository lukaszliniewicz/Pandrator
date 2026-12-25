# Next release

## Models

- **On Windows, language models start without an internet connection.** The LiteLLM package for Windows contains damaged word lists and downloaded them again when it was first used. Without a connection, no language model worked, not even one on the same computer. Pandrator now repairs the lists itself.

## Pandrator Manager

- **Uninstalling on Windows removes everything it should.** The uninstaller could leave a folder named `.pandrator-manager-uninstall-…` with a copy of the Manager's program next to the `Pandrator` folder. The script that removes them never started.
- **RVC starts on Windows when the path to Pandrator contains a space**, as in `C:\Users\Jan Kowalski`.

For everything up to now see the [0.20.6 release notes](release-notes-0.20.6.md).
