# Pandrator 0.20.3 changes

Changes since [0.20.2](release-notes-0.20.2.md).

## Updating

- **There is no database change after 0.20.2**, so 0.20.2 can open the data folder again. Coming from 0.20.1 or earlier, the first start runs the upgrade described in the [0.20.2 changes](release-changes-0.20.2.md).
- **MCP (0.9.6) and the Manager (0.9.34) are unchanged.**

## Models a provider shuts down

- **Before the date.** A generation plan and a language's readiness warn as soon as the provider has given a date, and MCP clients see the same warnings.
- **From the date on.** The speech settings say that the provider no longer offers the model, the model list marks it "(shut down)", and a request refused with 400, 404 or 410 names the date after the provider's own message.
- **It warns and never blocks.** The date is the provider's announcement, not a check of the model, and a provider can move it. No setting is changed.
- **Whose dates apply** is decided by the address a request goes to. Kokoro and other servers answer to names such as `tts-1` and are not affected, and Azure has its own dates. OpenAI added as a custom service, or reached at a regional address, is covered.
- **The default model of the OpenAI service stays `gpt-4o-mini-tts`.** OpenAI has no speech model to change it to, and compatible servers added without a model use that name.
- **The date of the `gpt-4o-mini-tts` alias** was missing and is now recorded with its snapshots.
- [Provider model lifecycle](reference/provider-lifecycle.md) has the dates, the sources and what to use instead.

## Translation project exports

- **Collecting an export** no longer depends on the version and address it was previewed on, only on the installation, your access and the files' hashes. A ZIP requested before an update finishes after it.
- **Running a preview** is still refused after an update or a change of address. Preview it again.
- **The Languages page** reopens a tab's last export if the tab stayed open at the same address, and forgets it only when Pandrator says it no longer exists. At a new address or in a new tab, collect it through MCP with its operation ID.
- A message about an earlier operation that could not be loaded goes away when a new preview succeeds.

## One run with different speech settings

These concern plain values such as `{"service": "openai", "model": "tts-1"}` sent for one run through MCP or the API. The web app and settings grouped under `tts` were not affected.

- **The run uses the model it was given.** It kept the project's saved model, and with a different service it sent that service the saved model's name.
- **The plan describes the run.** Its service, model, voice, language and language support were those of the saved settings.
