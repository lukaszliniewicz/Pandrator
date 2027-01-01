# Durable work and failure diagnosis

Long-running application jobs and Manager operations are durable work. Every
work item has a typed ID, normalized state, progress, cancellation capability,
and polling interval. Application work uses type `job`; host-management work
uses type `manager_operation`.

A first installation that kept Pandrator and went on without a component that
failed ends as `succeeded`; `left_out` then names each missing component and why.
Plan that component again on its own.

The MCP work projection deliberately omits raw queue payloads. Logs are bounded
and redacted. They include operational events and safe identifiers, not source
documents, prompts, credentials, arbitrary Manager task inputs, or raw results.

Generation and regeneration return `generation_operation_id`. Use
`pandrator_get_generation_operation` with that ID to follow preparation into
synthesis without changing handles. Bounded waits stop at the process ceiling,
45 seconds by default, and report `timed_out`; structured responses keep the
routine receipt small. Terminal synthesis includes selected-run
coverage: included, effective, generated, inherited and missing audio counts, missing-file
counts and `export_ready`. Read it independently with
`pandrator_get_generation_run_coverage` for any saved run. Readiness concerns
available selected audio, not artistic quality or rendering success.

`audio_version_side="before"` selects the pinned baseline of a recast audio
version. Ordinary runs, including RVC runs, use `after`; they have no separate
before/after recast manifest. The generated and inherited counts partition
effective selections. A run that renders only missing or stale blocks lists
the takes it keeps instead of copying them, and those listed takes still show
the run that made them, so `run_audio_count` overlaps the inherited count.

The operation ID is the durable admission job ID. Cancellation through
`pandrator_cancel_work` also follows its validated child after preparation succeeds.
Legacy `get_work` still returns individual jobs and `followup_work`.

## Why work is waiting, and how long it has left

A queued work item carries `queue`: its `lane` (`main` for long work,
`delivery` for exports, mix previews, bundles, subtitle evidence, repair
previews and speech plan preparation), its `position` in that lane (1 is
next), and a `reason`:

- `session_busy`: another job in the same session is running (`blocked_by`
  names it). Jobs in one session run one at a time; subtitle evidence is the
  exception and may run beside a render.
- `resource_busy`: another job holds a resource it needs, such as the GPU or a
  speech provider (`resource` names the key, `blocked_by` the holder).
- `worker_busy`: its lane is running work from another session (`blocked_by`),
  or, without `blocked_by`, the worker has not picked it up yet. A job that
  stays first in line without `blocked_by` while nothing else runs may have no
  worker to run it: report that to the operator rather than resubmitting.
- `scheduled`: it is waiting for a retry time (`available_at`).

A blocker in a session the caller cannot see is not named. Waiting is normal;
do not cancel and resubmit work because it is queued.

A running generation may carry `retry`: requests waiting on provider retries
(`pending_requests`, `max_attempt` of `attempt_limit`, `provider`,
`next_retry_in_seconds`). The progress detail says the same in words. Repeated
rate limits are worth reporting; the job keeps retrying on its own. After 10
blocks or 2 minutes it also carries `estimate`: `blocks_done`, `blocks_total`,
`blocks_per_minute` and `remaining_seconds`, from this run's own pace.

Before a run, the workflow plan's `generate_audio` step gives
`estimated_seconds` and `estimate_basis` when the workspace has a recent
completed run with the same provider, model and request count;
`estimate_basis: "no_history"` means there was nothing to compare with. The
estimate counts every block in the plan, so reused audio makes it an upper
bound.

To diagnose work:

1. inspect the work item;
2. read its bounded log;
3. distinguish retryable infrastructure failures from validation or revision
   failures;
4. inspect current session, provider, or Manager state; and
5. explain a safe next action before mutating anything.

Queued, running, waiting, succeeded, failed, and cancelled are the normalized
states. Cancellation is a request and may take time while a task reaches a safe
boundary. Retrying or re-executing must use the idempotency key associated with
the exact reviewed action.

Managed installations use one worker by default. An operator can opt into two
with `PANDRATOR_WORKER_COUNT=2` when launching Manager.
The additional process uses more memory. Independent cloud/local/CPU-render work
can overlap; a shared service, default GPU or session still serializes work.
Resource-blocked jobs remain queued without spending attempts. Inspect the
work and normal Manager runtime status before requesting more capacity; use
managed lifecycle controls for both workers. Provider quotas remain unchanged,
including quotas shared by separately configured endpoints.

`storage_pressure` on queued work is a recoverable capacity wait, not a failed
synthesis. Keep the returned work ID and pinned inputs. Progress detail reports
estimated additional bytes, available space, other reservations and headroom.
The same job checks again after 60 seconds without spending an attempt; compute
resources are released while it waits. After space is freed, monitor that work
instead of creating another generation, assembly or export. Never delete source
or take files as automatic recovery. Storage admission currently covers assembly,
soundtracks, project sound mixes and media/caption exports; book-video, PDF/bundle
creation and model downloads are outside this admission check. Estimates do not preallocate OS
storage or guarantee a quality-based encoder's eventual file size.

Canceling queued work ends this automatic retry. Its current work record clears
the wait deadline and retry guidance; the event history retains the earlier wait.
Canceling running work still waits for the worker to acknowledge the request.

`application_response_timeout` means the app did not reply within the transport
deadline. When a keyed write loses its answer, MCP first looks the key up for up
to 12 seconds (10 after a two-minute wait). The lookup says only whether the
request is running, completed or unknown. For a completed one MCP sends the same
request with the same key once more, within the same time: Pandrator checks the
current access and the arguments and returns its stored answer, or refuses.
Otherwise the error's `lookup` detail says what was found.
An `operation_outcome` of `not_delivered` means that nothing was sent: repeat the
request once Pandrator runs again. When `pandrator_control_runtime` answers with
the state `in_progress`, a service is still starting; read `pandrator_manager_status`
instead of starting it again.
A mutation may still have committed. Follow the returned recovery
actions: inspect current state and replay the exact request with the same
idempotency key when supported. Never invent a new key or assume failure means
no change. A connection failure remains `application_unavailable`.

Compilation-only POST previews explicitly report `safe_to_retry_read` on a
transport timeout. They do not enqueue, adopt, synthesize or refresh provider
health. Their stage `timings_ms` separates database/cast reads, normalization,
context, markup parsing, cast resolution and compilation. This is not a promise
that every POST is read-only. Unkeyed writes with an unknown outcome require
inspection, and keyed writes require exact replay with the original key.

Permanent session cleanup also uses durable work. Inspection and deletion
admission return small receipts; the full stored inventory is retrieved through
`pandrator_get_session_purge_inspection`. Work is deliberately independent of
the target session's lifetime. Deletion reuses its revision-bound purge journal
and rejects cancellation after journal claim. Idempotency reservations normally
last 24 hours (configurable up to 168); retained work remains available after
that reservation expires.

Comparison export queues `export.comparison` and publishes audio plus an ordered
take/checksum manifest. It does not synthesize or alter active audio selections.
Download the returned audio and manifest artifacts rather than requesting raw
queue payloads or embedding audio in status responses. A downloaded file is there
only when `state` is `completed`; otherwise call the download again.

## Passive dispatch runs

Subtitle correction and translation dispatch is passive pull work. Create a
dispatch run, then claim and process one batch at a time; the server does not
push source text to the MCP sidecar. Run list/get responses contain metadata
only. A claim is the disclosure boundary for that batch's canonical task,
source cues, timing policy, bounded boundary context, and short-lived lease
capability. The authoritative source is `batch.cue_rows` in the default compact
packet, decoded with `cue_columns` and `turns`, or `batch.cues` when requesting
`packet_format=standard`. Cue text and optional timing each occur in
one place. Boundary context is evidence only.

Keep the returned `lease_token` scoped to the matching batch ID. Renew it when
model work needs more time, or release the batch when abandoning it so another
worker can claim it. Lease expiry or a stale lease is a state conflict, not a
reason to submit with a different batch ID. Use idempotency keys for claim,
renew, release, and submit, retrying a logical request with the same key.

Submit a typed correction or translation `result`; raw `response_text` is a
legacy adapter path. Accepted batches advance to the next sequential claim. A
rejected result remains repairable under its valid lease. The final accepted
batch automatically finalizes the run. If transient materialization trouble
leaves it `finalizing`, claim once more: that call writes the result and answers
with the receipt. Repeating the final submission with its key does the same.
Accepted final batches are committed before expensive caption preparation, so
they survive a restart.

When the text of a run, a stage selection of its project or its output changes,
the next claim or submission says so with `source_changed` or
`finalization_conflict` and the run ends. Create a new run for the present text.
A new name for the source changes nothing.

PDF/EPUB source cleaning uses the same lease and idempotency principles but a
separate run type. Creation first queues deterministic extraction and indexing;
claiming while it is still preparing returns `run_preparing`. Once ready, the
run exposes six sequential editorial phases. Each phase requires an explicit
accept/reject decision for every server proposal and permits only phase-scoped
typed operations over disclosed block IDs.

Initial evidence is bounded, but models are not confined to detector output.
Use the leased extraction-inspection tool to browse, search, inspect context or
structure, and batch independent lookups. Returned live blocks become audited
valid targets. The final text-repair phase can replace a confirmed damaged
block without rewriting the whole document.

The source-cleaning dispatcher has no provider token or iteration budget.
`evidence_limit` bounds per-phase disclosure rather than model effort. The
final accepted phase deterministically applies and validates all operations,
then registers a selected `clean_text` artifact. A source, selection, or output
head change produces a finalization conflict instead of rebasing silently.

Speech-text optimization is the third passive run family. It starts ready from
a managed SRT, narration JSON, or TXT artifact, then exposes sequential batches
of stable `unit_id` values. Timing is present once on actionable SRT units and
absent from read-only boundary context. Submit every unit exactly once and in
order. Character and unit limits bound transport, not model tokens or effort;
Pandrator calls no model. The final batch registers `tts_optimized` only if the
pinned source, relevant selections, and previous output head remain unchanged.

Media-edit dispatch is a provider-free whole-recording run. Create it against
the active prepared media-edit revision, then claim its single immutable batch.
The claim discloses cue-level transcript evidence and current keep ranges, never
word arrays; cues wholly outside the recording duration are omitted. Return
only ordered whole-cue removal spans with reasons; use
`start_at_media_start=true` for captionless setup before the first cue and
`end_at_media_end=true` for trailing material after the last cue. An empty
`cuts` list is valid when no removal is warranted. Renew or release the lease
while reasoning, and submit with a stable idempotency key. Finalization creates
one new unreviewed revision only when the pinned revision ID, number, and
content hash are still active; a changed source fails without rebasing. After a
completed submission, list cuts with `pandrator_list_media_edit_cuts`, inspect
the relevant boundaries, refine one edge at a time when needed, then re-list
and re-inspect before approval and rendering.
