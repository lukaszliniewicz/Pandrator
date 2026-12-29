<script lang="ts">
  import { onMount, untrack } from 'svelte';
  import { Pause, Play, Square } from '@lucide/svelte';
  import { apiJson } from './api';
  import { appState } from './app-state.svelte';
  import { generationApi } from './domain-api';
  import { errorMessage } from './errors';
  import { isPausing, isUnderWay } from './generation-run-state';
  import { useGenerationWorkspace } from './generation-workspace-state.svelte';
  import type { GenerationActivitySummary, JobRecord } from './api-models';

  const RUN_LABELS: Record<string, string> = {
    queued: 'Waiting',
    running: 'Generating',
    pausing: 'Stopping after this passage',
    pause_requested: 'Stopping after this passage',
    paused: 'Paused',
    cancel_requested: 'Stopping'
  };

  let {
    sessionId,
    workspaceVisible,
    onusage
  }: {
    sessionId: string;
    workspaceVisible: boolean;
    onusage?: (activity: GenerationActivitySummary) => void;
  } = $props();
  const workspaceState = useGenerationWorkspace(untrack(() => sessionId));
  const store = workspaceState.summary;
  const summary = $derived(store.value);
  const run = $derived(summary?.active_run);
  let busy = $state(false);
  let error = $state('');
  // The summary knows runs under way only, so a failed one is looked up here.
  let followedJob = $state('');
  $effect(() => {
    if (run?.job_id) followedJob = run.job_id;
  });
  const listed = $derived(appState.jobs.find((job) => job.id === followedJob));
  // The list keeps the newest forty only, and other work may have pushed it out.
  let lookedUp = $state<JobRecord>();
  $effect(() => {
    const id = followedJob;
    if (run || !id || listed || lookedUp?.id === id) return;
    void apiJson<JobRecord>(`/jobs/${encodeURIComponent(id)}`)
      .then((job) => {
        if (followedJob === id) lookedUp = job;
      })
      .catch(() => undefined);
  });
  const failed = $derived(
    run
      ? undefined
      : [listed, lookedUp].find(
          (job) => job?.id === followedJob && job.status === 'failed'
        )
  );
  const active = $derived(
    [
      'queued',
      'running',
      'pausing',
      'pause_requested',
      'cancel_requested'
    ].includes(run?.status ?? '') ||
      ['queued', 'running'].includes(summary?.assembly?.status ?? '')
  );
  const activity = $derived(run ?? summary?.assembly);
  const percent = $derived(
    Math.max(
      0,
      Math.min(100, Math.round(Number(activity?.progress ?? 0) * 100))
    )
  );
  const label = $derived(
    run
      ? (RUN_LABELS[run.status] ?? '')
      : active
        ? 'Putting the audio together'
        : failed
          ? 'Generation stopped with an error'
          : ''
  );
  const shown = $derived(
    !workspaceVisible &&
      Boolean(
        active ||
        run ||
        failed ||
        workspaceState.playback.active ||
        error ||
        workspaceState.error ||
        store.status === 'failed'
      )
  );

  $effect(() => {
    const activity = run;
    if (activity?.usage) untrack(() => onusage?.(activity));
  });

  async function action(kind: 'pause' | 'resume' | 'cancel') {
    if (!run || busy) return;
    busy = true;
    error = '';
    try {
      await generationApi.runAction(run.id, kind);
      await store.load(true);
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      busy = false;
    }
  }

  $effect(() => {
    if (!workspaceVisible && !workspaceState.playback.active)
      untrack(() => workspaceState.releaseQueue());
  });

  // The summary is the only generation read retained on other project tabs.
  $effect(() => {
    if (!active) return;
    const interval = window.setInterval(
      () => {
        if (document.visibilityState === 'hidden') return;
        void store.load(true).catch(() => undefined);
      },
      appState.eventsHealthy ? 10_000 : 2_500
    );
    return () => window.clearInterval(interval);
  });

  onMount(() => {
    const disconnect = store.connect();
    const visible = () => {
      if (document.visibilityState === 'visible')
        void store.load(true).catch(() => undefined);
    };
    document.addEventListener('visibilitychange', visible);
    return () => {
      disconnect();
      document.removeEventListener('visibilitychange', visible);
    };
  });
</script>

{#if shown}
  <section
    class="generation-status sticky bottom-3 z-40 mt-8 flex flex-wrap items-center gap-3 rounded-2xl border border-[var(--line)] bg-[var(--paper-strong)] px-4 py-3 text-sm shadow-lg"
    aria-label="Generation status"
    data-testid="generation-status-bar"
  >
    <a
      class="font-semibold text-[var(--accent)]"
      href={`/sessions/${sessionId}/generation`}>Open generation</a
    >
    {#if label}<span class="font-medium">{label}</span>{/if}
    {#if active}
      <progress
        class="w-28"
        max="100"
        value={percent}
        aria-label="Generation progress"
      ></progress>
      <span
        class="muted min-w-0 flex-1 truncate text-xs"
        title={activity?.progress_detail ?? ''}
        >{activity?.progress_detail ??
          (run?.status === 'queued'
            ? 'It begins when other work is done.'
            : `${percent}%`)}</span
      >
    {:else if failed}
      <span class="muted min-w-0 flex-1 truncate text-xs"
        >{failed.progress_detail ??
          'Open generation to see what happened.'}</span
      >
      <button class="btn btn-secondary" onclick={() => (followedJob = '')}
        >Dismiss</button
      >
    {/if}
    {#if run && isUnderWay(run)}
      {#if !isPausing(run)}<button
          class="btn btn-secondary"
          disabled={busy}
          onclick={() => action('pause')}
          aria-label="Pause generation"><Pause size={15} /> Pause</button
        >{/if}
      <button
        class="btn btn-secondary"
        disabled={busy}
        onclick={() => action('cancel')}
        aria-label="Cancel generation"><Square size={15} /> Cancel</button
      >
    {:else if run?.status === 'paused'}
      <button
        class="btn btn-secondary"
        disabled={busy}
        onclick={() => action('resume')}
        ><Play size={15} /> Resume generation</button
      >
    {/if}
    {#if workspaceState.playback.active}
      <span class="muted text-xs">Playing segments</span>
      <button
        class="btn btn-secondary"
        onclick={() => workspaceState.playback.togglePause()}
        aria-label={workspaceState.playback.paused
          ? 'Resume playback'
          : 'Pause playback'}
        >{#if workspaceState.playback.paused}<Play size={15} />{:else}<Pause
            size={15}
          />{/if}</button
      >
      <button
        class="btn btn-secondary"
        onclick={() => workspaceState.playback.stop()}
        aria-label="Stop playback"><Square size={15} /></button
      >
    {/if}
    {#if error || workspaceState.error || store.status === 'failed'}
      <p class="w-full text-xs text-[var(--danger)]" role="alert">
        {error || workspaceState.error || store.error}
      </p>
      {#if store.status === 'failed'}<button
          class="btn btn-secondary"
          onclick={() => store.load(true).catch(() => undefined)}
          >Retry status</button
        >{/if}
    {/if}
  </section>
{/if}

<style>
  /* What gets the focus comes to rest above the bar, not behind it. */
  :global(html:has(.generation-status)) {
    scroll-padding-bottom: 7rem;
  }
</style>
