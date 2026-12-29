<script lang="ts">
  import { RefreshCw } from '@lucide/svelte';
  import { appState } from '$lib/app-state.svelte';
  import JobActivityList from '$lib/JobActivityList.svelte';
  import BackgroundWorkStatus from '$lib/BackgroundWorkStatus.svelte';
  import WorkNoticesButton from '$lib/WorkNoticesButton.svelte';
  import { errorMessage } from '$lib/errors';

  let refreshing = $state(false);
  let error = $state('');

  async function refresh() {
    if (refreshing) return;
    refreshing = true;
    error = '';
    try {
      await appState.refresh();
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      refreshing = false;
    }
  }
</script>

<div class="mx-auto max-w-7xl">
  <header class="flex flex-wrap items-end justify-between gap-4">
    <div>
      <h1 class="mt-2 text-4xl font-semibold">Activity &amp; logs</h1>
      <p class="muted mt-3">
        Inspect durable job logs, errors, retries, and replayable progress.
      </p>
    </div>
    <button onclick={refresh} aria-busy={refreshing} class="btn btn-secondary"
      ><RefreshCw size={16} class={refreshing ? 'animate-spin' : ''} />
      {refreshing ? 'Refreshing…' : 'Refresh'}</button
    >
  </header>
  {#if error}<p role="alert" class="mt-4 text-sm text-[var(--danger)]">
      {error}
    </p>{/if}
  <section class="surface mt-7 rounded-2xl p-5">
    <BackgroundWorkStatus jobs={appState.jobs} />
    <div class="mt-3"><WorkNoticesButton settings /></div>
  </section>
  <div class="mt-7"><JobActivityList jobs={appState.jobs} /></div>
</div>
