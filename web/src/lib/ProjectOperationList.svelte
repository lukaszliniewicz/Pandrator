<script lang="ts">
  import type { ApiSchema } from './api';

  type Line = ApiSchema<'ProjectOperationLine'>;
  let { items, onopen }: { items: Line[]; onopen: (id: string) => void } =
    $props();

  const WORK: Record<Line['action'], string> = {
    translate: 'Translate',
    generate: 'Generate speech in',
    export: 'Export',
    refresh_outputs: 'Renew the outputs of'
  };
  const ENDED: Record<string, string> = {
    completed: 'finished',
    partial: 'partly finished',
    failed: 'failed',
    canceled: 'cancelled'
  };
  /** The time, and the day where it was not today. */
  function when(value: string) {
    const date = new Date(value);
    return date.toLocaleString([], {
      ...(date.toDateString() === new Date().toDateString()
        ? {}
        : { day: 'numeric', month: 'short' }),
      hour: '2-digit',
      minute: '2-digit'
    });
  }
  function state(item: Line) {
    if (item.status === 'preview') return 'not started yet';
    if (item.status === 'canceling') return 'stopping';
    const ended = ENDED[item.status];
    return ended && item.finished_at
      ? `${ended} ${when(item.finished_at)}`
      : 'running';
  }
  function languages(item: Line) {
    const count =
      item.eligible_count || item.existing_count + item.skipped_count;
    return count === 1 ? 'one language' : `${count} languages`;
  }
</script>

{#if items.length}
  <div class="mt-5 border-t border-[var(--line)] pt-4">
    <h4 class="font-semibold">Earlier</h4>
    <ul class="mt-2 space-y-2 text-sm">
      {#each items as item (item.id)}<li>
          <button
            type="button"
            class="text-left font-semibold text-[var(--accent)]"
            onclick={() => onopen(item.id)}
            >{`${WORK[item.action]} ${languages(item)} · ${state(item)}`}</button
          >
        </li>{/each}
    </ul>
  </div>
{/if}
