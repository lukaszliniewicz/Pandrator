# Next release

## Installing on Windows

- **Opening the downloaded Manager again works.** It used to end in "Access is denied" while the Manager or its tray icon was running, and so did opening a newer Manager over an older one. ([#247](https://github.com/lukaszliniewicz/Pandrator/issues/247))
- **Kokoro installs without a C++ compiler.** The part it needs for Japanese is published only as source code, and an ordinary Windows computer cannot build it. The Manager now fetches it ready-made. ([#248](https://github.com/lukaszliniewicz/Pandrator/issues/248))
- **An optional engine that fails no longer takes Pandrator with it.** A first installation goes on without it, says which one is missing and why, and lets you try it again.
- **An engine that stops while it is being set up is reported as stopped,** with its exit code and the log to read. The message used to blame a timeout.
