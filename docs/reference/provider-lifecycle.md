# Provider model lifecycle

Pandrator can retain a model in a saved project after its provider announces a
shutdown. The model catalogue shows deprecation information beside the selected
model. Your settings stay unchanged until you explicitly choose a replacement.

Once a provider has given a shutdown date, a generation plan and a language's
readiness warn about it. From that date on, the model list also marks the model
as shut down, and a refused request names the date. Pandrator warns and still
sends the request, because a provider can move its date. The dates apply to the provider's own address: a
compatible server that answers to the same model names is not affected.
Provider account access and a healthy connection remain separate from catalogue
support.

## Announced TTS changes

| Provider | Affected model IDs | Shutdown |
| --- | --- | --- |
| Gemini API | `gemini-2.5-flash-preview-tts`, `gemini-2.5-pro-preview-tts`, `gemini-3.1-flash-tts-preview` | 30 January 2027 at the earliest |
| Vertex AI | `gemini-2.5-flash-lite-preview-tts` | 28 January 2027 |
| Vertex AI | `gemini-3.1-flash-tts-preview` | 28 February 2027 |
| Vertex AI | `gemini-2.5-flash-tts`, `gemini-2.5-pro-tts` | 15 June 2027 |
| OpenAI API | `tts-1`, `tts-1-hd`, `gpt-4o-mini-tts`, `gpt-4o-mini-tts-2025-03-20`, `gpt-4o-mini-tts-2025-12-15` | 6 January 2027 |
| ElevenLabs | `eleven_turbo_v2`, `eleven_turbo_v2_5` | Deprecated; no exact shutdown date is listed |

Google recommends `gemini-3.8-flash-tts` or `gemini-3.8-flash-lite-tts` for the
listed Google models. Both are registered in Pandrator. Select a replacement
and an appropriate voice, try a short passage, and listen before continuing a
long project. The Gemini API and Vertex AI have dates of their own, also for a
model that both offer.
[Google lifecycle information](https://ai.google.dev/gemini-api/docs/deprecations).

After 6 January 2027 OpenAI has no model for its Speech API, and it has not
announced a new one. Projects that use the OpenAI service need another speech
service for new audio; finished audio is not affected. These have dedicated
text-to-speech models:

- **audio.cpp**, which runs on your computer and is Pandrator's default;
- **Google Gemini** or **Vertex AI**, and **ElevenLabs**, with your own account;
- **a server with an OpenAI-compatible speech API**, such as Kokoro-FastAPI,
  added as a custom provider;
- **an Azure OpenAI deployment**, for a limited time. Microsoft retires `tts`,
  `tts-hd` and version 2025-03-20 of `gpt-4o-mini-tts` on 20 January 2027, and
  version 2025-12-15 on 15 June 2027.
  [Azure retirement schedule](https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/model-retirement-schedule).

OpenAI recommends `gpt-realtime-2.1-mini` through its Realtime API. That route
generates an assistant response from instructions and input text. The dedicated
Speech API has a different literal-text request contract, and its accepted-model
schema does not list the recommended Realtime model. Pandrator therefore keeps
the existing Speech API selections while showing the migration notice; it does
not automatically substitute a conversational response for narration. The
retirement table lists the unversioned `gpt-4o-mini-tts` alias in the same row
as its two dated snapshots, so all three shut down on 6 January 2027.
[OpenAI lifecycle information](https://developers.openai.com/api/docs/deprecations),
[Speech API](https://developers.openai.com/api/reference/resources/audio/subresources/speech/methods/create),
[Realtime conversations](https://developers.openai.com/api/docs/guides/realtime-conversations),
[alias information](https://developers.openai.com/api/docs/models/gpt-4o-mini-tts).

ElevenLabs recommends the corresponding `eleven_flash_v2` and
`eleven_flash_v2_5` models. Choose the replacement explicitly; the model overview
does not provide an exact Turbo shutdown date.
[ElevenLabs lifecycle information](https://elevenlabs.io/docs/overview/models).

The OpenAI and Azure information was checked on 22 December 2026, the rest on
13 October 2026. Follow the provider links for later changes. Saved audio,
project history, model settings, and
provider availability are independent: changing a model for future generation
does not rewrite earlier run settings.
