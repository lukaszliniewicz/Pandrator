<script lang="ts">
  import { onMount } from 'svelte';
  import { updated } from '$app/state';
  import { CircleAlert, X } from '@lucide/svelte';
  import { appState } from './app-state.svelte';
  import { errorMessage, isMissingPart, isNoAnswer } from './errors';

  // The net under everything that catches its own errors: without it a button
  // returns to its normal state and nobody learns that nothing was done.
  let message = $state('');
  let noAnswer = $state(false);
  // The bar above says so already, and goes when the server is back.
  const visible = $derived(
    Boolean(message) && !(noAnswer && appState.connection !== 'open')
  );

  /** A page opened before an update asks for files that are gone. */
  async function pageIsOutdated() {
    const outdated = await updated.check().catch(() => false);
    if (outdated) appState.pageIsOutdated();
    return outdated;
  }

  async function failed(reason: unknown) {
    if (!(reason instanceof Error) || reason.name === 'AbortError') return;
    const missing = isMissingPart(reason);
    if (missing && (await pageIsOutdated())) return;
    noAnswer = isNoAnswer(reason);
    message = missing
      ? 'This part of Pandrator could not be loaded. Try again.'
      : `Something could not be done: ${errorMessage(reason)}`;
  }

  onMount(() => {
    const rejected = (event: PromiseRejectionEvent) =>
      void failed(event.reason);
    const missing = () => void pageIsOutdated();
    window.addEventListener('unhandledrejection', rejected);
    window.addEventListener('vite:preloadError', missing);
    return () => {
      window.removeEventListener('unhandledrejection', rejected);
      window.removeEventListener('vite:preloadError', missing);
    };
  });
</script>

{#if visible}<div
    role="alert"
    class="pointer-events-none fixed inset-x-4 bottom-4 z-[100] flex justify-center"
  >
    <div
      class="pointer-events-auto flex max-w-xl items-start gap-3 rounded-xl border border-[var(--danger)]/40 bg-[var(--paper)] p-3 text-sm shadow-lg"
    >
      <CircleAlert class="mt-0.5 shrink-0 text-[var(--danger)]" size={18} />
      <span class="min-w-0 break-words">{message}</span>
      <button
        class="-m-1 shrink-0 rounded-lg p-1"
        aria-label="Close this message"
        onclick={() => (message = '')}><X size={16} /></button
      >
    </div>
  </div>{/if}
