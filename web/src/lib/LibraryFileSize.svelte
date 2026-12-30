<script lang="ts">
  import { onMount } from 'svelte';
  import { apiJson } from './api';
  import { formatBytes } from './artifact-display';
  import { errorMessage } from './errors';

  type LibraryFile = {
    bytes: number;
    unused_bytes: number;
    free_disk_bytes: number;
    needed_disk_bytes: number;
    enough_room: boolean;
    compact_at_next_start: boolean;
  };
  /** Below a fifth the gaps are soon filled again, and the wait is not worth it. */
  const WORTH_IT = 0.2;

  let file = $state<LibraryFile | null>(null);
  let busy = $state(false);
  let error = $state('');
  const offered = $derived(
    file !== null &&
      (file.compact_at_next_start ||
        (file.unused_bytes > 100 * 1024 ** 2 &&
          file.unused_bytes > file.bytes * WORTH_IT))
  );

  async function load() {
    try {
      file = await apiJson<LibraryFile>('/library-file');
    } catch (caught) {
      error = errorMessage(caught);
    }
  }
  async function ask(wanted: boolean) {
    busy = true;
    error = '';
    try {
      file = await apiJson<LibraryFile>('/library-file', {
        method: 'PUT',
        body: JSON.stringify({ compact_at_next_start: wanted })
      });
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      busy = false;
    }
  }
  onMount(load);
</script>

{#if file}
  <p class="mt-5 text-sm">
    The library's database takes {formatBytes(file.bytes)}{#if offered}, of
      which
      {formatBytes(file.unused_bytes)} are no longer used{/if}.
  </p>
  {#if file.compact_at_next_start}
    <p class="mt-2 text-sm" role="status">
      Pandrator makes it smaller at its next start. That start can take several
      minutes, and nobody can work in the library meanwhile.
    </p>
    <button
      type="button"
      class="btn btn-secondary mt-3"
      disabled={busy}
      onclick={() => ask(false)}>Leave it as it is</button
    >
  {:else if offered}
    <button
      type="button"
      class="btn btn-secondary mt-3"
      disabled={busy || !file.enough_room}
      onclick={() => ask(true)}>Make it smaller at the next start</button
    >
    {#if !file.enough_room}
      <p class="muted mt-2 text-xs">
        This needs {formatBytes(file.needed_disk_bytes)} of free space for a while,
        and {formatBytes(file.free_disk_bytes)} are free.
      </p>
    {/if}
  {/if}
{/if}
{#if error}<p class="mt-3 text-sm text-[var(--danger)]" role="alert">
    {error}
  </p>{/if}
