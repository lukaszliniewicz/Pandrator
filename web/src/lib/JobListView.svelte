<script lang="ts">
  import JobActivityList from './JobActivityList.svelte';
  import type { JobList } from './job-list.svelte';

  let { list }: { list: JobList } = $props();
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
