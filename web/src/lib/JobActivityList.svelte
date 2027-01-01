<script lang="ts">
  import { apiTimestamp } from './run-metrics';
  import { onMount, untrack } from 'svelte';
  import { goto } from '$app/navigation';
  import { errorMessage } from './errors';
  import {
    Ban,
    CheckCircle2,
    ChevronDown,
    CircleAlert,
    FileText,
    LoaderCircle,
    Play,
    RefreshCw
  } from '@lucide/svelte';
  import type { JobLogRecord as JobLog, JobRecord } from './api-models';
  import { appState } from './app-state.svelte';
  import { generationApi, jobApi } from './domain-api';
  import { projectCopyApi } from './project-copy-api';
  import { jobKindLabel, jobStatusLabel } from './job-labels';
  import { jobProgressDetail } from './job-progress';
  import { isStorageWait } from './job-status';
  import GenerationStartDialog from './GenerationStartDialog.svelte';

  let {
    jobs,
    allowCancel = true,
    onchanged
  }: {
    jobs: JobRecord[];
    allowCancel?: boolean;
    /** A job was stopped: the page reads its list again. */
    onchanged?: () => void;
  } = $props();
  let truncated = $state<Record<string, boolean>>({});
  let expanded = $state<Record<string, boolean>>({});
  let logs = $state<Record<string, JobLog[]>>({});
  let providerEffects = $state<Record<string, JobRecord['external_effect']>>(
    {}
  );
  let loading = $state<Record<string, boolean>>({});
  let errors = $state<Record<string, string>>({});
  let canceling = $state<Record<string, boolean>>({});
  let recovering = $state('');
  let recovery = $state<{
    sessionId: string;
    planRevisionId: string;
    runId: string;
    projectName: string;
    pausedRunLabel: string | null;
  } | null>(null);
  let recoveryController: AbortController | undefined;
  onMount(() => () => recoveryController?.abort());
  let opening = $state('');
  async function openCopy(job: JobRecord) {
    opening = job.id;
    errors[job.id] = '';
    try {
      const { result } = await projectCopyApi.get(job.id);
      if (result)
        await goto(
          `/sessions/${encodeURIComponent(result.source_session_id)}?workspace=${encodeURIComponent(result.workspace_id)}`
        );
    } catch (caught) {
      errors[job.id] = errorMessage(caught);
    } finally {
      opening = '';
    }
  }
  const projects = $derived(
    new Map(appState.sessions.map((item) => [item.id, item]))
  );

  function projectFor(job: JobRecord) {
    if (job.project) return job.project;
    const id = job.session_id || job.payload_json?.session_id;
    if (typeof id !== 'string' || !id) return null;
    const project = projects.get(id);
    return {
      id,
      name: project?.name ?? null,
      available:
        Boolean(project) &&
        !project?.trashed_at &&
        project?.status !== 'purging',
      trashed: Boolean(project?.trashed_at)
    };
  }

  function continuationRun(job: JobRecord) {
    const project = projectFor(job);
    const runId = job.generation_run_id || job.payload_json?.generation_run_id;
    if (
      job.kind !== 'generation.run' ||
      job.status !== 'failed' ||
      !project?.available ||
      typeof runId !== 'string' ||
      !runId
    )
      return null;
    return runId;
  }

  async function openContinuation(job: JobRecord) {
    const project = projectFor(job);
    const runId = continuationRun(job);
    if (!project || !runId || recovering || recovery) return;
    recovering = job.id;
    errors[job.id] = '';
    recoveryController?.abort();
    const controller = new AbortController();
    recoveryController = controller;
    try {
      const [source, summary] = await Promise.all([
        generationApi.run(runId, controller.signal),
        generationApi.summary(project.id, controller.signal)
      ]);
      if (controller.signal.aborted) return;
      if (source.session_id !== project.id || source.status !== 'failed')
        throw new Error(
          'This generation is no longer a failed run in this project. Open the project to check its current state.'
        );
      if (
        summary.active_run &&
        [
          'queued',
          'running',
          'pausing',
          'pause_requested',
          'cancel_requested'
        ].includes(summary.active_run.status)
      )
        throw new Error(
          'This project already has generation in progress. Open the project to follow it.'
        );
      if (!summary.plan_revision_id)
        throw new Error(
          'No active speech plan is available. Open the project to prepare its speech plan.'
        );
      recovery = {
        sessionId: project.id,
        planRevisionId: summary.plan_revision_id,
        runId: source.id,
        projectName: project.name || 'this project',
        pausedRunLabel:
          summary.active_run?.status === 'paused' ? 'the paused run' : null
      };
    } catch (caught) {
      if (!controller.signal.aborted) {
        errors[job.id] = errorMessage(caught);
        expanded[job.id] = true;
      }
    } finally {
      if (recoveryController === controller) recovering = '';
    }
  }

  async function continuationStarted() {
    const sessionId = recovery?.sessionId;
    recovery = null;
    if (sessionId)
      await goto(
        `/sessions/${encodeURIComponent(sessionId)}/generation?view=active`
      );
    void appState.refresh().catch(() => undefined);
  }

  function eventLabel(event: JobLog) {
    if (event.event_type === 'job.log')
      return String(event.payload_json.message ?? 'Log message');
    if (event.event_type === 'job.progress')
      return String(
        event.payload_json.detail ??
          `Progress ${Math.round(Number(event.payload_json.progress ?? 0) * 100)}%`
      );
    if (event.event_type === 'job.failed')
      return String(event.payload_json.message ?? 'Job failed');
    return event.event_type.replace(/^job\./, '').replaceAll('_', ' ');
  }

  function eventLevel(event: JobLog) {
    return String(
      event.payload_json.level ??
        (event.event_type === 'job.failed' ? 'ERROR' : 'INFO')
    ).toUpperCase();
  }

  function progressPercent(job: JobRecord) {
    const value = Number(job.progress ?? 0);
    return Math.round(
      Math.max(0, Math.min(1, Number.isFinite(value) ? value : 0)) * 100
    );
  }

  function currentDetail(job: JobRecord) {
    return jobProgressDetail(job);
  }

  // A load whose answer went stale while it ran (a status change, or a
  // forced reload asked for during it). Once it settles, its receipt is
  // dropped; an expanded job loads again and a collapsed one drops its logs
  // too, so opening it later loads afresh.
  const reloadAfter: Record<string, boolean> = {};
  /** Full loads begun per job, so that a quiet reading knows it is late. */
  const loadCount: Record<string, number> = {};
  const following: Record<string, boolean> = {};
  /** What a full load failed with, so that a later reading can take it back. */
  const loadError: Record<string, string> = {};

  async function loadLogs(id: string, force = false) {
    if (loading[id]) {
      if (force) reloadAfter[id] = true;
      return;
    }
    if (logs[id] && !force) return;
    loading[id] = true;
    loadCount[id] = (loadCount[id] ?? 0) + 1;
    errors[id] = '';
    try {
      const job = jobs.find((item) => item.id === id);
      const inspectProvider =
        job?.kind === 'voice.publish' ||
        job?.kind === 'voice.unpublish' ||
        job?.kind === 'voice.google_design';
      const [result, details] = await Promise.all([
        jobApi.logs(id),
        inspectProvider ? jobApi.get(id) : Promise.resolve(null)
      ]);
      logs[id] = result.items;
      truncated[id] = Boolean(result.truncated);
      if (inspectProvider) providerEffects[id] = details?.external_effect;
    } catch (caught) {
      errors[id] = loadError[id] = errorMessage(caught);
    } finally {
      loading[id] = false;
      if (reloadAfter[id]) {
        reloadAfter[id] = false;
        delete providerEffects[id];
        if (expanded[id]) void loadLogs(id, true);
        else delete logs[id];
      }
    }
  }

  // While a job runs, its open log is read again now and then. It stays as it
  // is when that fails, and an answer overtaken by a full load is dropped.
  const FOLLOW_MS = 4_000;
  async function followLog(id: string) {
    if (loading[id] || following[id]) return;
    following[id] = true;
    const before = loadCount[id];
    try {
      const result = await jobApi.logs(id);
      if (loadCount[id] !== before || !expanded[id]) return;
      logs[id] = result.items;
      truncated[id] = Boolean(result.truncated);
      if (errors[id] && errors[id] === loadError[id]) errors[id] = '';
    } catch {
      // The next turn tries again; the status change loads it in full.
    } finally {
      following[id] = false;
    }
  }
  const followed = $derived(
    jobs
      .filter(
        (job) =>
          expanded[job.id] &&
          ['running', 'cancel_requested'].includes(job.status)
      )
      .map((job) => job.id)
      .join(' ')
  );
  $effect(() => {
    if (!followed) return;
    const ids = followed.split(' ');
    const timer = setInterval(() => {
      if (document.visibilityState === 'visible')
        for (const id of ids) void followLog(id);
    }, FOLLOW_MS);
    return () => clearInterval(timer);
  });

  // The list holds compact records without a job's details, so an expanded
  // job reloads its logs and provider receipt whenever its status changes:
  // a receipt that did not exist yet when it was expanded appears once the
  // provider has answered. A collapsed job's receipt and logs are dropped
  // instead (or, while a load runs, its answer once it settles), so opening
  // it again shows nothing stale and loads them afresh.
  const seenStatus: Record<string, string> = {};
  $effect(() => {
    for (const job of jobs) {
      const previous = seenStatus[job.id];
      seenStatus[job.id] = job.status;
      if (previous === undefined || previous === job.status) continue;
      if (expanded[job.id]) untrack(() => void loadLogs(job.id, true));
      else
        untrack(() => {
          delete providerEffects[job.id];
          if (loading[job.id]) reloadAfter[job.id] = true;
          else delete logs[job.id];
        });
    }
  });

  async function toggle(id: string) {
    expanded[id] = !expanded[id];
    if (expanded[id]) await loadLogs(id);
  }

  async function cancel(job: JobRecord) {
    if (canceling[job.id]) return;
    canceling[job.id] = true;
    try {
      const updated = await jobApi.cancel(job.id);
      Object.assign(job, updated);
      onchanged?.();
      await Promise.all([
        appState.refresh(),
        expanded[job.id] ? loadLogs(job.id, true) : Promise.resolve()
      ]);
    } catch (caught) {
      errors[job.id] = errorMessage(caught);
      // No longer what the log failed with: reading it does not take this back.
      delete loadError[job.id];
      expanded[job.id] = true;
    } finally {
      canceling[job.id] = false;
    }
  }
</script>

<div class="surface overflow-hidden rounded-2xl">
  {#each jobs as job (job.id)}
    {@const project = projectFor(job)}
    {@const continuation = continuationRun(job)}
    {@const effect = providerEffects[job.id] ?? job.external_effect}
    {@const storageWait = isStorageWait(job)}
    <article class="border-b border-[var(--line)] last:border-0">
      <div class="flex flex-wrap items-start gap-4 p-4 lg:items-center">
        {#if job.status === 'queued'}
          <LoaderCircle class="muted" size={19} />
        {:else if ['running', 'cancel_requested'].includes(job.status)}
          <LoaderCircle class="animate-spin text-[var(--accent)]" size={19} />
        {:else if job.status === 'succeeded'}
          <CheckCircle2 class="text-[var(--success)]" size={19} />
        {:else if job.status === 'canceled'}
          <Ban class="muted" size={19} />
        {:else}
          <CircleAlert class="text-[var(--danger)]" size={19} />
        {/if}
        <div class="min-w-0 flex-1">
          <button
            onclick={() => toggle(job.id)}
            class="flex w-full items-center gap-2 text-left"
            aria-expanded={Boolean(expanded[job.id])}
            aria-describedby={`job-state-${job.id}`}
          >
            <span class="truncate font-semibold">{jobKindLabel(job.kind)}</span
            ><ChevronDown
              class={`muted transition-transform ${expanded[job.id] ? 'rotate-180' : ''}`}
              size={15}
            />
          </button>
          <div id={`job-state-${job.id}`} class="muted mt-1 text-xs">
            {storageWait ? 'Waiting for storage' : jobStatusLabel(job.status)} -
            {new Date(apiTimestamp(job.created_at)).toLocaleString()}
          </div>
          {#if currentDetail(job) && !storageWait}<p
              class="muted mt-1 truncate text-xs"
              title={currentDetail(job)}
            >
              {currentDetail(job)}
            </p>{/if}
          {#if job.error_message}<p
              class="mt-1 whitespace-pre-line text-xs [overflow-wrap:anywhere]"
              class:line-clamp-4={!expanded[job.id]}
              class:text-[var(--danger)]={!storageWait}
              class:muted={storageWait}
              role={storageWait ? 'status' : undefined}
            >
              {job.error_message}
            </p>{/if}
          {#if storageWait && job.available_at}
            <p class="muted mt-2 text-xs">
              Next check <time datetime={job.available_at}
                >{new Date(
                  apiTimestamp(job.available_at)
                ).toLocaleString()}</time
              >
            </p>
          {/if}
          {#if project}
            <div
              class="muted mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs"
            >
              <span
                class="break-words [overflow-wrap:anywhere] lg:truncate"
                title={project.name || project.id}
              >
                {project.name || `Project ${project.id.slice(0, 8)}`}
              </span>
              {#if project.available}
                <a
                  class="font-semibold text-[var(--accent)]"
                  href={`/sessions/${encodeURIComponent(project.id)}`}
                  >Open project</a
                >
              {:else if project.trashed}
                <span>In Trash — restore the project to continue.</span>
                <a class="font-semibold text-[var(--accent)]" href="/sessions"
                  >Open projects</a
                >
              {:else}
                <span>Project unavailable</span>
              {/if}
            </div>
          {/if}
        </div>
        <div class="flex w-full flex-col gap-2 lg:w-52 lg:shrink-0">
          <div
            class="w-full"
            role="progressbar"
            aria-label={`${jobKindLabel(job.kind)} progress`}
            aria-valuemin="0"
            aria-valuemax="100"
            aria-valuenow={progressPercent(job)}
          >
            <div class="h-1.5 overflow-hidden rounded-full bg-[var(--line)]">
              <div
                class="h-full bg-[var(--accent)] transition-[width]"
                style={`width:${progressPercent(job)}%`}
              ></div>
            </div>
            <div class="muted mt-1 text-right text-xs">
              {progressPercent(job)}%
            </div>
          </div>
          <div
            class="flex flex-wrap justify-end gap-2"
            aria-label="Job actions"
          >
            <button
              onclick={() => {
                expanded[job.id] = true;
                loadLogs(job.id, true);
              }}
              class="btn btn-sm btn-secondary"
              aria-describedby={`job-state-${job.id}`}
              ><FileText size={14} /> Logs</button
            >
            {#if job.kind === 'project.copy.current' && job.status === 'succeeded'}
              <button
                onclick={() => openCopy(job)}
                disabled={Boolean(opening)}
                class="btn btn-sm btn-secondary"
                >{opening === job.id ? 'Opening…' : 'Open copy'}</button
              >
            {/if}
            {#if continuation}
              <button
                onclick={() => openContinuation(job)}
                disabled={Boolean(recovering) || Boolean(recovery)}
                class="btn btn-sm btn-secondary"
                aria-label={`Continue unfinished audio for ${project?.name || 'this project'}`}
                ><Play size={14} />
                {recovering === job.id
                  ? 'Loading continuation…'
                  : 'Continue unfinished audio…'}</button
              >
            {/if}
            {#if allowCancel && ['running', 'queued', 'cancel_requested'].includes(job.status)}
              <button
                onclick={() => cancel(job)}
                disabled={canceling[job.id] ||
                  job.status === 'cancel_requested'}
                class="btn btn-sm border-[var(--danger)]/40 text-[var(--danger)]"
                aria-describedby={`job-state-${job.id}`}
                ><Ban size={14} />
                {canceling[job.id] || job.status === 'cancel_requested'
                  ? 'Canceling...'
                  : 'Cancel'}</button
              >
            {/if}
          </div>
        </div>
      </div>
      {#if expanded[job.id]}
        <div
          class="job-log border-t border-[var(--line)] bg-[var(--paper)] px-4 py-3"
        >
          <div class="mb-2 flex items-center justify-between gap-3">
            <strong class="text-xs">Job log</strong><button
              onclick={() => loadLogs(job.id, true)}
              disabled={loading[job.id]}
              class="btn btn-sm btn-quiet"
              ><RefreshCw
                class={loading[job.id] ? 'animate-spin' : ''}
                size={13}
              /> Refresh</button
            >
          </div>
          {#if effect}
            <section
              class="mb-3 rounded-xl border border-[var(--line)] bg-[var(--paper-strong)] p-3 text-xs"
              aria-label="Provider operation receipt"
            >
              <p class="font-semibold">
                Provider operation · {effect.service_id}
              </p>
              <p class="muted mt-1">
                {effect.state === 'rejected'
                  ? 'Google rejected the creation request. Check the error above before submitting a new request.'
                  : effect.state === 'completed'
                    ? effect.binding_state === 'not_applied'
                      ? 'The provider completed the operation. The local voice was not changed.'
                      : effect.binding_state === 'stale'
                        ? 'The upload completed, but the local reference changed. This provider copy is marked stale.'
                        : effect.binding_state === 'removed'
                          ? 'Provider removal completed and the local registration was removed.'
                          : effect.operation === 'voice.google_design'
                            ? 'The Google voice was created and saved in the library.'
                            : 'The upload completed and the local registration is ready.'
                    : effect.state === 'prepared'
                      ? 'The operation was prepared. No provider request has been sent by this attempt.'
                      : 'The provider outcome is not confirmed. Check the provider before submitting another operation.'}
              </p>
              {#if effect.provider_voice_id}<p class="mt-2 break-all">
                  Provider voice ID: {effect.provider_voice_id}
                </p>{/if}
            </section>
          {/if}
          {#if errors[job.id]}<p
              class="text-xs text-[var(--danger)]"
              role="alert"
            >
              {errors[job.id]}
            </p>
          {:else if loading[job.id] && !logs[job.id]}<p
              class="muted py-4 text-center text-xs"
            >
              Loading log...
            </p>
          {:else if logs[job.id]?.length}
            {#if truncated[job.id]}<p class="muted mb-2 text-xs">
                Only the last {logs[job.id].length.toLocaleString('en-GB')} lines
                are shown.
              </p>{/if}
            <div
              class="max-h-96 overflow-auto rounded-xl border border-[var(--line)] bg-[var(--paper-strong)] font-mono text-xs leading-5"
            >
              {#each logs[job.id] as event (event.id)}
                <div
                  class:error-line={eventLevel(event) === 'ERROR'}
                  class:warning-line={eventLevel(event) === 'WARNING'}
                  class="log-line grid gap-x-3 border-b border-[var(--line)] px-3 py-2 last:border-0 sm:grid-cols-[10rem_4.5rem_1fr]"
                >
                  <time class="muted"
                    >{new Date(
                      apiTimestamp(event.created_at)
                    ).toLocaleString()}</time
                  ><span class="font-bold">{eventLevel(event)}</span><span
                    class="whitespace-pre-wrap break-words"
                    >{eventLabel(event)}{#if event.payload_json.trace}<span
                        class="mt-1 block whitespace-pre-wrap text-[var(--danger)]"
                        >{String(event.payload_json.trace)}</span
                      >{/if}</span
                  >
                </div>
              {/each}
            </div>
          {:else}<p class="muted py-4 text-center text-xs">
              No log entries were recorded.
            </p>{/if}
        </div>
      {/if}
    </article>
  {:else}
    <div class="muted p-10 text-center">No jobs recorded.</div>
  {/each}
</div>

{#if recovery}
  <GenerationStartDialog
    sessionId={recovery.sessionId}
    planRevisionId={recovery.planRevisionId}
    planLabel={recovery.projectName}
    settingsSourceRunId={recovery.runId}
    initialMode="continue"
    pausedRunLabel={recovery.pausedRunLabel}
    onclose={() => (recovery = null)}
    onstarted={continuationStarted}
  />
{/if}

<style>
  .error-line {
    background: color-mix(in srgb, var(--danger) 8%, transparent);
    color: var(--danger);
  }
  .warning-line {
    background: color-mix(in srgb, var(--warning) 8%, transparent);
  }
  @media (max-width: 640px) {
    .log-line {
      grid-template-columns: 1fr;
    }
    .job-log {
      padding-inline: 0.65rem;
    }
  }
</style>
