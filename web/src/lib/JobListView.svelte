<script lang="ts">
  import { untrack } from 'svelte';
  import { appState } from './app-state.svelte';
  import JobActivityList from './JobActivityList.svelte';
  import type { JobList } from './job-list.svelte';

  let { list }: { list: JobList } = $props();

  // On a page that has just been opened the list is read before the first event
  // can arrive, and a job may end in between: then it is read once more.
  let deaf = !appState.eventsHealthy;
  $effect(() => {
    if (!deaf || !appState.eventsHealthy) return;
    deaf = false;
    untrack(() => void list.refresh());
  });
</script>

{#if list.error}<p role="alert" class="mb-4 text-sm text-[var(--danger)]">
    {list.error}
    <button class="btn btn-sm btn-secondary ml-2" onclick={() => list.refresh()}
      >Try again</button
    >
  </p>{/if}
{#if list.loaded}
  <JobActivityList jobs={list.jobs} onchanged={() => void list.refresh()} />
  {#if list.olderError}<p
      role="alert"
      class="mt-4 text-center text-sm text-[var(--danger)]"
    >
      {list.olderError}
    </p>{/if}
  {#if list.olderCursor}<div class="mt-4 text-center">
      <button
        class="btn btn-sm btn-secondary"
        disabled={list.loadingOlder}
        onclick={() => void list.older()}>Show older</button
      >
    </div>{/if}
{:else if !list.error}
  <p class="muted p-10 text-center">Loading jobs…</p>
{/if}
