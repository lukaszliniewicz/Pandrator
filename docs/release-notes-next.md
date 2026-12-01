# Next release

## Manager

- `pandrator-manager update --component ID` keeps the component's stored
  settings (compute, quantization, model selection) unless the command gives
  them; it no longer fails for audio.cpp with "The manager could not complete
  the request".
- An update that would download installed audio.cpp models again (their files
  differ from the versions the Manager pins) lists them with their size and
  asks before it starts.

See the [0.16.1 release notes](release-notes-0.16.1.md).
