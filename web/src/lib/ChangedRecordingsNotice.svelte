<script lang="ts">
  import { untrack } from 'svelte';
  import { useGenerationWorkspace } from './generation-workspace-state.svelte';

  /** Says before an export that some recordings speak an older text. */
  let { sessionId }: { sessionId: string } = $props();
  const store = useGenerationWorkspace(untrack(() => sessionId)).summary;
  const count = $derived(store.value?.changed_after_recording ?? 0);
</script>

{#if count}<div
    class="flex flex-wrap items-center gap-3 rounded-xl border border-[var(--warning)]/40 bg-[var(--warning-soft)] p-4 text-sm"
    role="status"
  >
    <p class="min-w-0 flex-1 basis-60">
      {count === 1
        ? 'One passage was changed after it was recorded, so the export will say its older text.'
        : `${count} passages were changed after they were recorded, so the export will say their older text.`}
    </p>
    <a
      class="btn btn-sm btn-secondary"
      href={`/sessions/${sessionId}/generation?filter=stale`}
      >{count === 1 ? 'Show it' : 'Show them'}</a
    >
  </div>{/if}
