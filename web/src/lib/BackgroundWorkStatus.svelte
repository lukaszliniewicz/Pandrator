<script lang="ts">
  import { managerApi } from './admin-api';
  import { appState } from './app-state.svelte';
  import type { JobRecord } from './api-models';

  let {
    jobs,
    /** Only what asks for attention: work under way, or a worker that is gone. */
    brief = false
  }: { jobs: JobRecord[]; brief?: boolean } = $props();
  type WorkerService = {
    id: string;
    process?: { pid?: number } | null;
    health?: { state?: string } | null;
  };
  let worker = $state<WorkerService | null>(null);
  // A worker that starts or is busy for a moment is no news.
  const GONE_AFTER_MS = 60_000;
  let goneSince: number | null = null;
  let gone = $state(false);
  const running = $derived(
    jobs.filter((job) => ['running', 'cancel_requested'].includes(job.status))
  );
  const queued = $derived(jobs.filter((job) => job.status === 'queued'));
  const runningKinds = $derived(
    Array.from(new Set(running.map((job) => job.kind))).map((kind) =>
      kind === 'project.copy.current'
        ? 'Project copy'
        : ['dubbing.transcribe', 'transcription.quick'].includes(kind)
          ? 'Transcription'
          : kind.replaceAll('.', ' ').replaceAll('_', ' ')
    )
  );
  const workerState = $derived(
    !worker
      ? 'unknown'
      : worker.process === null
        ? 'stopped'
        : worker.process?.pid && worker.health?.state === 'healthy'
          ? 'healthy'
          : worker.process?.pid && worker.health?.state === 'degraded'
            ? 'slow'
            : worker.process?.pid && worker.health?.state === 'unhealthy'
              ? 'unhealthy'
              : 'unknown'
  );

  $effect(() => {
    const identity = appState.identityKey;
    worker = null;
    goneSince = null;
    gone = false;
    if (!appState.isAdministrator) return;
    let active = true;
    let refreshing = false;
    const current = () =>
      active && appState.isAdministrator && appState.identityKey === identity;
    async function refreshWorker() {
      if (refreshing || !current()) return;
      refreshing = true;
      try {
        const result = await managerApi.services<{ items?: WorkerService[] }>();
        if (current()) {
          worker =
            result.items?.find((item) => item.id === 'pandrator.worker') ??
            null;
          if (workerState === 'stopped' || workerState === 'unhealthy') {
            goneSince ??= Date.now();
            gone = Date.now() - goneSince >= GONE_AFTER_MS;
          } else {
            goneSince = null;
            gone = false;
          }
        }
      } catch {
        if (current()) worker = null;
      } finally {
        refreshing = false;
      }
    }
    void refreshWorker();
    const timer = setInterval(() => void refreshWorker(), 30_000);
    return () => {
      active = false;
      clearInterval(timer);
    };
  });
</script>

{#if brief}
  {#if gone}<p role="status" class="mb-4 text-sm">
      Jobs are not being worked on: Pandrator's worker has not answered for a
      minute.
      <a href="/activity" class="font-semibold text-[var(--accent)]"
        >See activity and logs</a
      >
    </p>{/if}
  {#if running.length || queued.length}<p class="mb-4 text-sm">
      <a href="/activity" class="font-semibold text-[var(--accent)]"
        >{running.length} running, {queued.length} waiting</a
      >
    </p>{/if}
{:else}
  <div aria-label="Background work status" class="space-y-1 text-sm">
    <p>{running.length} running · {queued.length} queued</p>
    {#if runningKinds.length}<p class="muted text-xs">
        Running: {runningKinds.join(', ')}. Queued jobs may wait for this work.
      </p>{/if}
    {#if appState.isAdministrator}<p class="muted text-xs">
        {#if workerState === 'healthy'}Worker is running. Job counts do not
          indicate free capacity.
        {:else if workerState === 'stopped'}Worker is stopped. Queued jobs need
          a running worker.
        {:else if workerState === 'slow'}Worker is running but slow to answer.
          The computer may be busy.
        {:else if workerState === 'unhealthy'}Worker is not healthy. Check setup
          and activity logs.
        {:else}Worker health is unknown. Check setup if queued work does not
          start.{/if}
      </p>{/if}
    <a
      href="/activity"
      class="inline-block text-xs font-semibold text-[var(--accent)]"
      >Inspect activity and logs</a
    >
  </div>
{/if}
