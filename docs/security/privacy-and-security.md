# Privacy and security

Pandrator stores projects locally. Where their contents are processed depends
on the service selected for each stage and on how the installation is exposed.
Check those choices before processing sensitive documents, media or voice samples.

Report a suspected security fault privately through GitHub's private
vulnerability reporting form; see [SECURITY.md](../../SECURITY.md).

## Data-flow overview

| Action | Data involved | Where it can go |
| --- | --- | --- |
| Local transcription | Source audio/video processing copy | Configured local transcription service and local storage |
| Local TTS | Speech text, settings, local voice reference | Local TTS service and local storage |
| Cloud LLM correction/translation | Selected subtitle or document batches, instructions, glossary, request metadata | Configured LLM provider |
| DeepL translation | Selected text and request metadata | DeepL |
| Cloud TTS | Speech text, voice/model identifiers, optional reference material | Configured speech provider |
| Passive dispatch | Claimed subtitle batch and context | The model/runtime selected by the MCP host |
| Optional web research | Query terms and bounded source requests | Configured research service and retrieved sites |
| URL import (Administrators only) | Source URL and media request metadata | Source service and `yt-dlp`-supported network endpoints |

Local services keep stage data on the host, but backups, operating-system
telemetry, crash collection, and third-party model wrappers have their own
policies. “Local” describes the Pandrator architecture, not every dependency
in existence.

## Credentials

Provider credentials are write-only through normal application APIs and are
redacted from routine diagnostics and job events. Supported storage includes:

- the local Pandrator database;
- Windows Credential Manager, macOS Keychain, or Linux Secret Service through
  the optional credential-store integration;
- owner-restricted secret files where supported;
- environment variables for documented deployments; and
- platform secret stores for containers and pods.

For language models and speech services, a key saved in Connections comes
before one in the environment, and a key or a variable such as
`OPENAI_API_KEY` is used only for the service it belongs to. An endpoint of
your own, such as an OpenAI-compatible server, gets a key only when you enter
one for it or name a variable for it in Connections. A speech server with a
variable of its own, such as `VOXCPM_API_KEY`, gets that one wherever the
server runs. Pandrator does not read `.env` files.

Protect the data directory and use full-disk encryption where appropriate.
Never place tokens in prompts, source artifacts, issue reports, Git, MCP tool
arguments, or non-secret target configuration.

## Network exposure

Local application and recovery interfaces bind to loopback by default. Remote
access is opt-in. Ordinary access requires account authentication; optional
project links provide scoped visitor access. Prefer a VPN or stable
HTTPS reverse proxy. Configure exact public origins, trusted hosts, and the
actual proxy-hop count. Restrict any non-loopback listener with host firewall
or platform network policy.

Local speech and transcription servers (audio.cpp, Kokoro and others) have no
password of their own. The Manager starts them for this computer only, on
127.0.0.1, where every program that runs on the computer can reach them. Keep
that address: do not open their ports in a firewall or a router, and let other
devices reach them through Pandrator. A server that is not needed can be stopped
in the Manager under Activity; keep the browser and the speech programs up to
date. XTTS v2 is the exception until you update it: one that an earlier version
of Pandrator installed listens on every network the computer is in. Update it in
the Manager, or block port 8020 in the firewall.

Plain HTTP is only for an explicitly accepted private-network topology and an
exact restricted CIDR. It is not appropriate for public Internet access.

Pandrator defaults to Solo. An Administrator can explicitly enable named
accounts and shared workspaces for a small team. Each person uses their own
account and each assistant needs its own approved resources/scopes; sharing an
Owner password, local Manager credential or managed MCP bearer does not create
separate user identities. This is a small-team application, not a public
self-registration or untrusted multi-tenant hosting service.

Workspace membership governs team content; instance Administrator status does
not grant blanket access to private content. Workspace Members can edit/process/
export ordinary shared content; Managers additionally govern membership. Only
instance Administrators can acquire missing models or manage accounts. Personal
credentials and libraries do not silently become shared through a project copy.
Read [Solo, accounts and workspaces](../guides/collaboration.md) for setup,
read-only Can view grants, revocation and recovery.

### Addresses other accounts may use

The owner's own workspace may use any address, such as a language model or a
speech server on this computer or in the home network. Every other workspace
may use public addresses only. Otherwise anybody with an account could have
Pandrator ask the router, a printer or another program on the server, and read
the answer. This holds for the addresses of language models and speech
services, for redirects from them, and for everything a job of that workspace
connects to. Pandrator looks up the name each time and checks every address it
stands for.

An Administrator can allow single addresses for all accounts, each with its
port, for instance `192.168.1.4:11434` for a model server that the team shares.
Accounts that used such a server before this rule existed need that too. The
Manager and voice conversion (RVC) belong to Pandrator itself and need no
permission.

Three gaps remain. A name could change its address between the check and the
connection. `yt-dlp` follows redirects by itself when it imports from a web
address, which only Administrators can do. If Pandrator reaches the Internet
through a proxy, a name that only the proxy can look up is not checked.

The folders and programs of the computer are shown to its owner alone, not to
other accounts or to visitors with a project link.

## What deleting permanently removes

**Delete permanently** removes a project's texts and audio, its exports, and the
corrections reviewers sent through its links; those links stop working. Copies
of the project are projects of their own and stay. The hourly maintenance then
clears what was kept outside the project:

- the texts held by the finished job that made a copy;
- saved answers to requests, one day after the request;
- voice previews, once they are older than the time set for logs and temporary
  history (30 days unless you change it). A preview from which a voice was made
  belongs to that voice and stays.

Some things stay on purpose:

- **The original file** you uploaded, unless you tick it in the dialog, which
  lists the sources that no other project uses. It belongs to the source library.
  There you can delete it later: move it to the trash, show the trash, and choose
  **Delete permanently**. The file, its previews and its name are then gone. A
  source that a project, a voice or a sound still uses is refused.
- **The text cache**, `cache/text-pipeline.sqlite3` in the data folder. It
  holds sentences from all books in their spoken form, up to 200,000 entries, so
  that preparing a book again takes seconds. It does not know which book a
  sentence came from, and emptying it with every deletion would mean preparing
  all other books anew. You can delete the file while Pandrator is not running;
  it is made again.
- **Costs and the job list**, without the texts. The project's name can stay
  with them.
- **Voices** and the recordings and transcripts they were made from.
- **Backups**, and whatever a provider keeps.

The source of a project with several languages can be deleted when its last
language version is gone. If you let the trash empty itself (Application
settings), that applies to sources too, from the moment they are moved there.

The database reuses the space of deleted rows over time and does not overwrite
it at once. Full-disk encryption protects what is left there.

## Optional project links

Public links are disabled by default. An Administrator can enable them in
Application settings. A project owner or workspace Manager can then issue a
time-limited link for project management or translation review. Treat the full
URL as a credential and send it privately.

A management link allows processing with the project's configured resources,
which can incur provider charges. A translation-review link exposes its pinned
translation, and saves proposed corrections; an authorized project editor must
inspect and accept them before they become the selected translation. Whoever
makes the link decides whether it also shows the original text (ticked at first)
and plays the video (not ticked). Anyone who can play the video can also save
it. Both are checked at every request, and no other recording, file or language
can be opened with the link.
Visitors use separate browser credentials and do not sign in as the owner.
See [project links and translation review](../guides/project-links.md) for exact
permissions, revocation and draft recovery.

## MCP boundary

`pandrator-mcp` can run as a Manager-owned loopback Streamable HTTP service or
as a local stdio process beside the agent host. Both are bound to one target.
Tool schemas do not accept origins, proxies, CA paths, tokens, or arbitrary
files. Hidden files and folders inside an approved folder are left out. One tool
takes an address: an assistant with an Administrator's rights can ask the host to
fetch a recording from the web. The adapter validates network zone, redirect policy, target identity,
scopes, response bounds, and credential audience before forwarding a bounded
application or Manager operation.

Managed HTTP uses a separate owner-protected bearer file and accepts protocol
requests only on loopback. It validates `Host` and `Origin`; its bearer is not
an application token and is never returned through Manager or MCP tools. Host
configuration containing that bearer is private user configuration. Remote
deployments should keep using stdio beside the agent and a fixed authenticated
Pandrator HTTPS target rather than publishing the loopback MCP service.

Application and app-down Manager recovery use separate audiences and
credentials. The Manager's permanent local bearer remains on the target host.
Use a stable idempotency key when the operation supports one. Before retrying
an uncertain write without a key, inspect whether it already succeeded.
Consequential Manager work uses an immutable reviewed plan.

The host model sees subtitle content when it claims a passive batch. Whether
that model runs locally or sends prompts to a provider is controlled by the
MCP host. Pandrator cannot make a cloud-hosted agent local by calling the
workflow “passive.”

PDF/EPUB parsing and deterministic cleanup remain local. Enabling agentic
document cleanup sends its bounded working text and instructions to the LLM
provider configured in Pandrator; it is not processed by the MCP host's passive
dispatcher. See the
[document-ingestion reference](../reference/document-ingestion.md) for the
stage and artifact boundaries.

Use the least scopes needed. Read-only explanation does not need session or
Manager mutation authority. Exact scope recipes and enrollment behavior are in
the [MCP guide](../../pandrator_mcp/README.md).

## Voice and media rights

A technically usable voice sample is not automatically consented or lawful.
Obtain permission, respect publicity and personality rights, provider/model
terms, and applicable copyright law. Keep provenance with custom voices and
models. The same applies to imported media and URL downloads.

Pandrator does not determine whether your intended cloning, translation,
dubbing, or distribution is lawful.

## Diagnostics and sharing

Manager diagnostics exclude its databases, sessions, credential files, and raw
environment variables, and redact known sensitive fields and local paths.
Third-party libraries and providers can still emit unexpected content.

Before sharing a diagnostic bundle:

1. open it locally;
2. inspect filenames and text logs;
3. remove media, transcript excerpts, paths, or provider identifiers you do
   not intend to disclose;
4. never post a credential or authorization URL; and
5. prefer a private support channel for sensitive reproduction material.

## Operator checklist

- Know which provider receives each document, subtitle, audio, or voice sample.
- Keep local data and credential stores owner-readable.
- Use full-disk encryption and independent backups where appropriate.
- Expose only the application and optional bounded recovery surface.
- Use HTTPS or a VPN and pin remote identities.
- Keep deployment secrets outside images, repositories, and prompts.
- Review agent scopes and plan effects before writes.
- Inspect diagnostics before sharing them.
- Confirm rights and consent for source media and voices.
