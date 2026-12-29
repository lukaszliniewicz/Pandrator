<script lang="ts">
  import { CircleAlert, LoaderCircle, X } from '@lucide/svelte';
  import { onMount } from 'svelte';
  import { appState } from './app-state.svelte';
  import {
    MANAGER_TERMINAL_STATES,
    managerOperationStore,
    operationNote
  } from './manager-operation-store.svelte';

  let cancelling = $state(false);
  let dismissedOperation = $state('');
  const trackedOperation = $derived(managerOperationStore.operation);
  const operation = $derived(
    trackedOperation?.id === dismissedOperation ? null : trackedOperation
  );
  const error = $derived(managerOperationStore.error);

  async function cancel() {
    if (
      !appState.isAdministrator ||
      !operation ||
      MANAGER_TERMINAL_STATES.has(operation.state)
    )
      return;
    cancelling = true;
    try {
      await managerOperationStore.cancel();
    } finally {
      cancelling = false;
    }
  }

  function dismiss() {
    if (!operation) return;
    dismissedOperation = operation.id;
  }

  onMount(() => {
    return managerOperationStore.connect((current) => {
      if (current && !MANAGER_TERMINAL_STATES.has(current.state)) {
        dismissedOperation = '';
      }
    });
  });
</script>

{#if operation}
  {@const terminal = MANAGER_TERMINAL_STATES.has(operation.state)}
  <aside
    class="mb-5 rounded-2xl border border-[var(--accent)] bg-[var(--accent-soft)] p-4"
    aria-live="polite"
  >
    <div class="flex flex-wrap items-center gap-3">
      {#if terminal && operation.state !== 'succeeded'}
        <CircleAlert class="shrink-0 text-[var(--warning)]" size={18} />
      {:else}
        <LoaderCircle
          class={`shrink-0 ${!terminal ? 'animate-spin' : ''}`}
          size={18}
        />
      {/if}
      <div class="min-w-0 flex-1">
        <div class="text-sm font-semibold">
          {operation.state === 'succeeded'
            ? 'The changes to your local models and services are done'
            : operation.state === 'cancelled'
              ? 'The changes to your local models and services were cancelled'
              : operation.state === 'recovery_required'
                ? 'The changes to your local models and services failed and could not be undone: recovery is required'
                : terminal
                  ? 'The changes to your local models and services failed'
                  : 'Changing your local models and services'}
        </div>
        {#if operationNote(operation)}<div class="muted mt-1 text-xs">
            {operationNote(operation)}
          </div>{/if}
      </div>
      <a class="btn btn-sm btn-secondary" href="/providers?tab=local"
        >View details</a
      >
      {#if !terminal && appState.isAdministrator}
        <button
          class="btn btn-sm btn-secondary"
          disabled={cancelling}
          onclick={cancel}
        >
          Cancel safely
        </button>
      {:else if terminal}
        <button
          class="btn btn-icon btn-secondary"
          aria-label="Dismiss operation status"
          onclick={dismiss}
        >
          <X size={16} />
        </button>
      {/if}
    </div>
    {#if !terminal}
      <div class="mt-3 h-1.5 overflow-hidden rounded-full bg-black/10">
        <div
          class="h-full rounded-full bg-[var(--accent)] transition-[width]"
          style={`width:${Math.round(operation.progress * 100)}%`}
        ></div>
      </div>
    {/if}
    {#if error}<p class="mt-2 text-xs text-[var(--danger)]">{error}</p>{/if}
  </aside>
{/if}
