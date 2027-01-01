# Connecting to Pandrator

The MCP server usually runs beside the assistant and is bound to one Pandrator (its target), chosen
in the configuration. No tool changes the address, the access or the folders.
`pandrator_get_target_status` shows what is set. The commands below are typed by the person in a
terminal.

The folders for sources and downloads are on the computer where the MCP server runs, also when
Pandrator is elsewhere: files travel between the two and can go on after an interruption.

## Where Pandrator can be

- **On this computer.** The profile's `workspace` is the folder that contains `Pandrator`: `/srv`
  for `/srv/Pandrator`. The address is found by itself and may change.
- **At home or in a VPN.** Prefer HTTPS. Plain HTTP must be allowed in the profile together with the
  exact private range (CIDR). Pandrator needs a strong password, its exact public origin and trusted
  hosts, and a firewall that lets in only this network.
- **On a server.** Behind an HTTPS reverse proxy with a valid certificate. Set the public origin and
  the number of proxies in front of it; the profile uses the same origin, and redirects are refused.
  The Manager's own access stays private.
- **In a container.** Keep the workspace and the Manager's state on lasting volumes: without them
  the target has a new identity and must be enrolled again.

If you help to set this up, show the person the addresses, open ports and volumes you propose before
anything is reachable from outside, leave placeholders for secrets, and say how to test it and how
to take it back. DNS, TLS and firewall are their decision. For links to outside people see
`collaboration`: the public origin must be this HTTPS address. A link is never a target.
`PANDRATOR_SECURITY_LOG=stdout`, or a file, logs sign-ins for tools such as fail2ban.

## Enrolling

1. Install the MCP package with its `credential-stores` extra; the keychain of the system must be
   unlocked.
2. Add the target with only the scopes that are needed (the package's README shows how).
3. `pandrator-mcp target login NAME`; without a browser on this computer add `--headless`.
4. `pandrator-mcp doctor --target NAME`
5. `pandrator-mcp host-config HOST --target NAME` prints the entry for the assistant's
   configuration.

An access lasts 30 days, or 1 to 90 with `--expires-in-days`. When it has ended, calls fail with
`authentication_required`; the person logs in again, which also replaces the old one. More scopes
always need a new login. The identity of the installation is remembered: if another answers at the
address, the connection is refused.

**Recovery access** reaches the Manager when Pandrator is down. It has an address of its own, set
with `pandrator-mcp target configure-recovery NAME --origin HTTPS_ORIGIN`, and its own login,
`pandrator-mcp target login NAME --manager-recovery`, for at most 30 days.

## Ending an access

The owner ends it at the installation: `pandrator --data-dir DATA auth automation-client list`, then
`revoke CLIENT_ID --yes`; for recovery the same with `pandrator-manager --workspace WORKSPACE`. Then
`pandrator-mcp target logout NAME --yes`, for recovery `pandrator-mcp target logout NAME
--manager-recovery --yes` as well, and last `pandrator-mcp target remove NAME --yes` tidy up this
computer. This second part alone ends nothing, and neither deletes projects.
