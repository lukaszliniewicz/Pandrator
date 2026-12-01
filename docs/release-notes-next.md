# Next release

## audio.cpp 0.9.7

- Linux: 0.16.1 shipped audio.cpp 0.9.6, whose archives need glibc 2.43, so
  local speech failed to install on Ubuntu 24.04, Debian 13 and Fedora 39 to
  43. 0.9.7 needs glibc 2.38 (CPU, Vulkan) or 2.35 (CUDA), and the Manager
  now checks the system's glibc before it downloads anything, saying which
  version is needed when it is too old (for example Ubuntu 22.04 and Debian
  12).
- New voices: kale-tts-1 Nano and Tiny (ten English voices, two of them
  British), KittenTTS 2 Mini (fifteen languages, 113 voices; a voice speaks
  only its own language) and PocketTTS Greek (voice Eleni).
- KittenTTS Mini 0.8 keeps Leo as its default voice.
- MOSS VoiceGen refuses seed 4294967295: its request spells that seed as
  `-1`, which audio.cpp 0.9.7 reads as "pick a random seed". Every other
  seed works as before.
- Moving to 0.9.7 downloads no installed speech model again.

## Workflow plans

- A workflow plan that would generate speech and then export is refused
  before anything runs. Generated takes reach an export only once they are
  assembled, so such a plan synthesised every block and then exported the
  audio assembled earlier (or the run it named), or failed when there was
  none. The refusal names the way forward: a direct export of the audio
  already there, or generating first and then a direct export of that run.

## Manager

- `pandrator-manager update --component ID` keeps the component's stored
  settings (compute, quantization, model selection) unless the command gives
  them; it no longer fails for audio.cpp with "The manager could not complete
  the request".
- An update that would download installed audio.cpp models again (their files
  differ from the versions the Manager pins) lists them with their size and
  asks before it starts.

See the [0.16.1 release notes](release-notes-0.16.1.md).
