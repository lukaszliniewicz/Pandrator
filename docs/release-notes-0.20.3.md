[![Download for Windows (.exe)](https://img.shields.io/badge/Download_for_Windows-.exe-2563eb?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.20.3/PandratorManager-0.9.34-windows-x86_64.exe) [![Download for Linux (.AppImage)](https://img.shields.io/badge/Download_for_Linux-.AppImage-168572?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.20.3/PandratorManager-0.9.34-x86_64.AppImage)

# Pandrator 0.20.3

**OpenAI's speech models stop on 6 January 2027**, all of them, and OpenAI has no replacement that is certain to read the text word for word. Pandrator now says so before a run, and [the documentation lists what to use instead](https://github.com/lukaszliniewicz/Pandrator/blob/v.0.20.3/docs/reference/provider-lifecycle.md).

- **Models a provider shuts down.** Generation plans and language readiness warn once a provider has given a date. From that date on, the settings and the model list mark the model as shut down, and a refused request says why instead of only `HTTP 404`. This also covers Google's three preview voices, whose date was 17 November. Settings are never changed for you, and compatible servers that use the same model names are not affected.
- **Finished exports of a translation project can be collected after an update.** **Collect outputs** refused an export made before Pandrator was updated or its address changed, and the languages had to be exported again. It now collects it, and finds a ZIP already prepared from it instead of making a second one.
- **A different speech model for one run is used.** Through MCP or the API, a run given its own `model` as a plain value spoke with the project's saved model. The web app was not affected.
- **Updating.** There is no database change after 0.20.2. Coming from 0.20.1 or earlier, the first start upgrades the database; read the [0.20.2 release notes](https://github.com/lukaszliniewicz/Pandrator/releases/tag/v.0.20.2) first. MCP (0.9.6) and the Manager (0.9.34) are unchanged.

Thanks to @samarthputhraya for reporting OpenAI's date and to @Tuhin-SnapD for correcting it.

[Detailed changes](https://github.com/lukaszliniewicz/Pandrator/blob/v.0.20.3/docs/release-changes-0.20.3.md).

Includes **Pandrator 0.20.3**, **MCP 0.9.6**, and **Manager 0.9.34**. Use the Windows or Linux Manager download to install or update; the Windows launcher is unsigned. `SHA256SUMS` covers release assets. GitHub's source archives are intended for developers.
