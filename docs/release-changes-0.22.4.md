# Pandrator 0.22.4 changes

Changes since [0.22.3](release-notes-0.22.3.md).

## Transcription on your own computer

- **Whisper** hears pieces of at most 28 seconds, cut at the pauses of the recording. Before, pieces of several minutes reached it, each part was heard together with the text before it, and a sentence could come back many times. In half an hour of lectures, 2.5 of 100 words were wrong instead of 15.
- **Parakeet** is cut at pauses of 1.5 seconds and hears at most two minutes at once. It finds the ends of sentences better, and a long recording needs less memory on the graphics card.
- **Minimum silence, Maximum speech and Forced chunk size** now decide where a recording is cut for Whisper and Parakeet. Before, a silence under one second and the longest speech had no effect, and a chunk size made Parakeet worse. A longer piece than an engine hears well is not possible. With the default silence of 800 ms both engines are cut at pauses of 1.5 seconds; another value you set is used as it is, from 300 ms up, and the longest piece can be 5 seconds or more.
- This needs **Voice activity detection**, which is on unless you switched it off. Without it the engine cuts as before.
- A piece without any pause is cut at its quietest spot.
- Qwen3 ASR and MOSS work as before.

## Versions

Pandrator 0.22.4. MCP 0.9.16, Manager 0.9.43 and the database are unchanged.
