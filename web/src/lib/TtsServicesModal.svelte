<script lang="ts">
  import { X } from '@lucide/svelte';
  import { appState } from './app-state.svelte';
  import ServiceManager from './ServiceManager.svelte';
  import { modalFocus } from './modal-focus';

  let {
    workspaceId,
    onclose
  }: {
    /** The project's own workspace: its services are the ones to change. */
    workspaceId?: string;
    onclose: () => void;
  } = $props();

  const team = $derived(
    appState.collaborationEnabled ? workspaceId : undefined
  );
  const teamName = $derived(
    appState.workspaces.find((item) => item.id === team)?.name
  );
</script>

<div
  class="fixed inset-0 z-[80] grid place-items-center bg-black/45 p-3 backdrop-blur-sm"
  role="presentation"
  onclick={(event) => event.target === event.currentTarget && onclose()}
>
  <div
    use:modalFocus={{ onclose }}
    class="surface flex max-h-[95vh] w-full max-w-7xl flex-col overflow-hidden rounded-3xl"
    role="dialog"
    aria-modal="true"
    aria-labelledby="tts-services-modal-title"
  >
    <header
      class="flex items-center justify-between border-b border-[var(--line)] px-6 py-4"
    >
      <h2 id="tts-services-modal-title" class="text-xl font-semibold">
        Speech services{teamName ? ` of ${teamName}` : ''}
      </h2>
      <button
        onclick={onclose}
        class="btn btn-icon btn-secondary"
        aria-label="Close speech services"><X size={18} /></button
      >
    </header>
    <div class="modal-scroll min-h-0 flex-1 p-5 sm:p-7">
      <ServiceManager workspaceId={team} workspaceName={teamName} />
    </div>
  </div>
</div>
