<script lang="ts">
  import { onMount } from 'svelte';
  import { Bell, BellOff } from '@lucide/svelte';
  import { workNotices } from './work-notices.svelte';

  /** Beside running work only the offer; the page of activity also turns it off. */
  let { settings = false }: { settings?: boolean } = $props();
  onMount(() => workNotices.read());
</script>

{#if workNotices.on}
  {#if settings}<p class="flex flex-wrap items-center gap-3 text-sm">
      <span
        >This browser tells you when work that took more than a minute ends.</span
      >
      <button
        type="button"
        class="btn btn-sm btn-secondary"
        onclick={() => workNotices.turnOff()}
        ><BellOff size={15} /> Stop telling me</button
      >
    </p>{/if}
{:else if workNotices.permission === 'denied'}
  {#if settings}<p class="muted text-sm">
      This browser does not allow messages from Pandrator. You can change that
      in the browser's settings for this site.
    </p>{/if}
{:else if workNotices.permission !== 'none'}<button
    type="button"
    class="btn btn-sm btn-secondary"
    title="A message from this browser when work that takes more than a minute ends, fails or needs you"
    onclick={() => void workNotices.turnOn()}
    ><Bell size={15} /> Tell me when it is done</button
  >{/if}
