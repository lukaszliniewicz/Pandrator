<script lang="ts">
  import { X } from '@lucide/svelte';
  import GlobalSettingsPanel from './GlobalSettingsPanel.svelte';
  import OutputSettingsPanel from './OutputSettingsPanel.svelte';
  import SettingsPanel from './SettingsPanel.svelte';
  import type { SettingsPayload } from './api-models';
  import { modalFocus } from './modal-focus';
  import { appState } from './app-state.svelte';
  import ChoiceDialog from './ChoiceDialog.svelte';
  let {
    section,
    title,
    description = '',
    sessionId,
    initialOverride = {},
    onpersisted,
    onclose
  }: {
    section: string;
    title: string;
    description?: string;
    sessionId?: string;
    initialOverride?: Record<string, unknown>;
    onpersisted?: (payload: SettingsPayload) => void | Promise<void>;
    onclose: () => void;
  } = $props();
  let panel = $state<{ changed: () => boolean }>();
  let confirmClose = $state(false);
  function leave() {
    if (panel?.changed()) confirmClose = true;
    else onclose();
  }
</script>

<div
  class="fixed inset-0 z-[75] grid place-items-center bg-black/45 p-3 backdrop-blur-sm"
  role="presentation"
  onclick={(event) => event.target === event.currentTarget && leave()}
>
  <div
    use:modalFocus={{ onclose: leave }}
    class="surface flex max-h-[94vh] w-full max-w-6xl flex-col overflow-hidden rounded-3xl"
    role="dialog"
    aria-modal="true"
    aria-labelledby="settings-modal-title"
  >
    <header
      class="flex items-start justify-between gap-4 border-b border-[var(--line)] px-6 py-5"
    >
      <div>
        <h2 id="settings-modal-title" class="text-2xl font-semibold">
          {title}
        </h2>
        <p class="muted mt-1 text-sm">
          {sessionId
            ? 'For this project'
            : 'For all projects of this workspace that have no choice of their own'}
        </p>
        {#if description}<p class="muted mt-2 max-w-3xl text-sm">
            {description}
          </p>{/if}
      </div>
      <button onclick={leave} class="rounded-xl p-2" aria-label="Close settings"
        ><X size={20} /></button
      >
    </header>
    <div class="modal-scroll min-h-0 flex-1 bg-[var(--paper)] p-5 sm:p-7">
      {#if sessionId && section === 'output'}<OutputSettingsPanel
          bind:this={panel}
          {sessionId}
          {onpersisted}
        />{:else if sessionId}<SettingsPanel
          bind:this={panel}
          {sessionId}
          {section}
          {title}
          {initialOverride}
          {onpersisted}
        />{:else}{#key `${appState.contentKey}:${appState.activeWorkspace?.allowed_actions.join(',') ?? ''}`}<GlobalSettingsPanel
            bind:this={panel}
            {section}
            workspaceId={appState.collaborationEnabled
              ? appState.activeWorkspaceId || undefined
              : undefined}
            workspaceName={appState.collaborationEnabled
              ? (appState.activeWorkspace?.name ?? 'this workspace')
              : 'your projects'}
          />{/key}{/if}
    </div>
  </div>
</div>

{#if confirmClose}<ChoiceDialog
    title="Close without saving?"
    description="The settings in this window have not been saved."
    cancelLabel="Keep editing"
    oncancel={() => (confirmClose = false)}
    choices={[{ label: 'Discard changes', primary: true, onselect: onclose }]}
  />{/if}
