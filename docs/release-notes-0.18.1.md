[![Download for Windows (.exe)](https://img.shields.io/badge/Download_for_Windows-.exe-2563eb?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.18.1/PandratorManager-0.9.34-windows-x86_64.exe) [![Download for Linux (.AppImage)](https://img.shields.io/badge/Download_for_Linux-.AppImage-168572?style=for-the-badge)](https://github.com/lukaszliniewicz/Pandrator/releases/download/v.0.18.1/PandratorManager-0.9.34-x86_64.AppImage)

# Pandrator 0.18.1

**Behind a reverse proxy or tunnel on the same machine, Pandrator now sees who is connecting and that the connection is HTTPS.**

- **Serving with `--proxy-hops`.** In 0.18.0 and earlier, the server discarded the proxy's `X-Forwarded-*` headers, so every request looked like plain HTTP from 127.0.0.1. Sign-in throttling treated every caller as local and never applied, the audit log recorded 127.0.0.1, and the sign-in status reported neither remote access nor a secure connection. The server now accepts those headers from a proxy on the same machine (any loopback address) and discards them from anyone else.
- **Nothing changes without `--proxy-hops`**, which includes every installation the Manager runs on its own.
- **Updating.** No database changes; 0.18.0 can open the library again if you go back. The Manager and MCP are unchanged.

[Detailed changes](https://github.com/lukaszliniewicz/Pandrator/blob/v.0.18.1/docs/release-changes-0.18.1.md).

Includes **Pandrator 0.18.1**, **MCP 0.9.3**, and **Manager 0.9.34**. Use the Windows or Linux Manager download to install or update; the Windows launcher is unsigned. `SHA256SUMS` covers release assets. GitHub's source archives are intended for developers.
