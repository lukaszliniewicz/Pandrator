# Pandrator MCP threat model

## Protected assets

- application and Manager credentials;
- provider credentials stored by Pandrator;
- source documents, generated media, and artifact metadata;
- host installation state and managed service processes;
- immutable workflow and Manager plan digests;
- audit identity, idempotency records, and durable work state.

## Trust boundaries

| Mode | Boundary | Required controls |
|---|---|---|
| Local managed | stdio host → sidecar → validated local Manager → loopback Pandrator | exact Manager process identity, protected descriptor and credential, loopback-only endpoints |
| LAN/VPN | sidecar → configured private origin | explicit CIDR and HTTP acknowledgement, DNS entirely within CIDR, no redirects or inherited proxy |
| External HTTPS | sidecar → public TLS origin | hostname verification, exact scheme/host/port, public-only DNS answers, identity pinning |
| Externally managed | sidecar → application only | scoped application credential, no Manager gateway, platform secret store |
| App-down recovery | sidecar → separate Manager HTTPS origin | distinct audience-bound expiring credential, Manager identity pin, remote-agent policy, plan/digest confirmation |

## Principal threats and controls

**Addresses chosen by a model.** No tool accepts the address of the Pandrator
to talk to, a proxy, a credential, or a CA path: only `TargetRegistry` turns a
named profile into an endpoint. One tool does take an address:
`pandrator_import_source_url` has the Pandrator host fetch a recording from the
`http` or `https` address the model names. It needs the rights of an
Administrator, which the owner of a Solo installation has, and addresses on the
host's own network are refused. What remains is that the address itself can
carry information out: text hidden in a source could ask an assistant to fetch
an address with words from another project in it. Let your assistant ask before
it uses this tool, and look at the address.

**DNS rebinding or mixed-zone resolution.** Resolution occurs through network
policy before every request. All answers must belong to one accepted trust
zone; link-local, metadata, multicast, and unspecified addresses are rejected.
Redirects are disabled.

**Credential disclosure.** Profiles contain only approved backend handles.
`CredentialResolver` is the only secret-resolution boundary. Secret wrappers
hide `repr` and string conversion. Downstream response size is bounded and
Pandrator's redactor sanitizes work results, events, and errors.

**Confused deputy between application and Manager.** Application and recovery
credentials have distinct audiences and scopes. The Manager's permanent local
client secret never leaves the target host. Manager writes require target-side
policy in addition to application scopes.

**Target replacement.** Enrollment pins application ID, canonical origin, and
Manager ID. A mismatch fails closed and requires explicit re-enrollment.

**Replay or duplicate mutation.** Writes that would do their work twice, such as
starting a run or creating a project, take an idempotency key. Plan-backed
operations bind that key to the authenticated subject, target, action,
normalized argument digest, and immutable plan digest. Some writes have no such
key, among them moving a project to the trash and back, deleting an output,
managing members and links, creating a pronunciation, and importing from an
address. After an uncertain answer to one of these, look whether it has happened
before you repeat it.

Artifact download is the narrow exception: its identity is the immutable
artifact ID plus a sanitized filename inside one configured output root.
Existing matching bytes are reused, a file with other content keeps its name
and the download gets another, partial bytes are resumed and verified, and
publication is atomic.

**Filesystem escape or local-file exfiltration.** Models can select only an
operator-approved root name and a relative path returned by browsing. Absolute
paths are never returned by tools. Hidden files and folders inside a root, where
programs keep keys and settings, are neither listed nor read; a person who wants
to use one approves that folder itself. Import walks path components with
no-follow file descriptors, excludes symlinks, accepts only non-empty regular
files, and rechecks file identity and metadata after streaming. Download sanitizes the
leaf filename, rejects symlink destinations, and remains inside the configured
output root.

**Prompt injection from source content.** Guides are packaged product
knowledge, not retrieval over user documents. Source text is data, never tool
instruction. Tool catalogs and next actions are registered server-side.

**Overbroad agent authority.** Scoped principals, action risk classes,
review-first plans, target-side maximum policy, explicit confirmations, and
auditable work records provide independent enforcement layers.
