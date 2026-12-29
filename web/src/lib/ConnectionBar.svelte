<script lang="ts">
  import { PlugZap, RefreshCw } from '@lucide/svelte';
  import { appState } from './app-state.svelte';

  const words = $derived(
    {
      open: '',
      away: 'Pandrator is not answering. Start it again if it is not running. This page reconnects by itself and keeps what you typed.',
      starting:
        'Pandrator is starting. This page reconnects by itself and keeps what you typed.',
      updated:
        'Pandrator was updated. Save what you are working on, then reload this page.'
    }[appState.connection]
  );
</script>

<div role="status" class="sticky top-16 z-30 md:top-3">
  {#if words}<div
      class="mb-5 flex flex-wrap items-center gap-3 rounded-xl border border-[var(--warning)]/40 bg-[var(--paper)] p-3 text-sm shadow-lg"
    >
      <PlugZap class="shrink-0 text-[var(--warning)]" size={18} />
      <span class="min-w-0 flex-1 basis-60">{words}</span>
      {#if appState.connection === 'updated'}<button
          class="btn btn-sm btn-primary"
          onclick={() => location.reload()}
          ><RefreshCw size={14} /> Reload</button
        >{/if}
    </div>{/if}
</div>
