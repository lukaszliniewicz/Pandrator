# Pandrator 0.18.1 changes

Changes since [0.18.0](release-notes-0.18.0.md). One fix, for Pandrator served behind a reverse proxy or tunnel on the same machine.

## Updating

- **No database changes.** 0.18.0 opens the library as before, so going back needs no restore.
- **The Manager (0.9.34) and MCP (0.9.3) are unchanged**, and no speech engine or model changes.

## Serving behind a proxy on the same machine

- **What was wrong.** `serve --proxy-hops N` has the app read `X-Forwarded-For`, `X-Forwarded-Proto`, `X-Forwarded-Host` and `X-Forwarded-Port` through werkzeug's `ProxyFix`. Waitress, which runs the app, clears those headers from every peer it has not been told to trust, and it had not been told, so the app never saw them. Behind a tunnel or reverse proxy every request arrived as plain HTTP from 127.0.0.1.
- **What that did.** Sign-in and automation-approval throttling exempt a loopback caller in a single-owner installation, so neither applied to anyone; the audit and security events recorded 127.0.0.1 instead of the client; `/api/v1/auth/status` reported `remote_access` and `secure_transport` as false; public review links, had they been switched on, would have skipped their HTTPS requirement and set their guest cookie without the Secure flag.
- **What happens now.** With `--proxy-hops` the server keeps the forwarded headers from a loopback peer (127.0.0.0/8, `::1`, or an IPv4-mapped loopback address) and clears them from every other peer, as waitress does. `ProxyFix` still reads them, with the configured number of hops. Without `--proxy-hops` waitress's own handling is unchanged.
- **Not covered.** A reverse proxy on another machine is still not trusted: its forwarded headers are cleared. Run the proxy on the same machine, or reach Pandrator through a tunnel that connects locally.
- **Tests.** `tests/test_loopback_proxy_trust.py` sends forwarded headers through a real waitress server: believed from 127.0.0.1 and `::1` with `--proxy-hops`, ignored without it and from a peer that is not loopback, and `/api/v1/auth/status` then reports remote, secure access. The serve tests check that the trust follows `--proxy-hops`.
