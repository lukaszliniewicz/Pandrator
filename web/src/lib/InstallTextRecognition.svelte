<script module lang="ts">
  /** The installation this tab began; it outlives the page that began it. */
  let started = $state('');
</script>

<script lang="ts">
  import { onMount } from 'svelte';
  import { managerApi } from './admin-api';
  import { appState } from './app-state.svelte';
  import { errorMessage } from './errors';
  import ManagerPlanDialog, {
    type ManagerPlan
  } from './ManagerPlanDialog.svelte';
  import {
    MANAGER_TERMINAL_STATES,
    managerOperationStore,
    type ManagerOperation
  } from './manager-operation-store.svelte';

  const COMPONENT = 'text_recognition';
  let plan = $state.raw<ManagerPlan | null>(null);
  let asking = $state(false);
  const installed = $derived(
    appState.capabilities.services?.text_recognition === true
  );
  let error = $state('');
  const operation = $derived(managerOperationStore.operation);
  const working = $derived(
    Boolean(operation && !MANAGER_TERMINAL_STATES.has(operation.state))
  );

  // Another operation may have taken its place while this page was away.
  const installing = $derived(working && operation?.id === started);

  async function ask() {
    asking = true;
    error = '';
    try {
      plan = await managerApi.plan<ManagerPlan>({
        kind: 'install',
        desired: { [COMPONENT]: {} }
      });
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      asking = false;
    }
  }

  async function install() {
    const chosen = plan;
    plan = null;
    if (!chosen) return;
    try {
      const submitted = await managerApi.submit<ManagerOperation>({
        plan_id: chosen.id,
        plan_digest: chosen.digest,
        accepted_confirmations: chosen.confirmations.map((item) => item.key)
      });
      started = submitted.id;
      managerOperationStore.setOperation(submitted);
      await managerOperationStore.refresh();
    } catch (caught) {
      error = errorMessage(caught);
    }
  }

  // The bar at the top of every page shows the progress and a failure.
  onMount(() => {
    // It may have been installed while this page was not open.
    if (!installed) void appState.refreshCapabilities();
    return managerOperationStore.connect((current) => {
      if (!started || current?.id !== started) return;
      if (current.state === 'succeeded') void appState.refreshCapabilities();
      if (MANAGER_TERMINAL_STATES.has(current.state)) started = '';
    });
  });
</script>

{#if installed}
  <p role="status" class="text-sm">
    Text recognition is installed. Clean the text again to read these pages.
  </p>
{:else if appState.isAdministrator && managerOperationStore.status?.available}
  <div class="flex flex-wrap items-center gap-3">
    <button class="btn btn-secondary" disabled={asking || working} onclick={ask}
      >{installing ? 'Installing…' : 'Install text recognition'}</button
    >
    {#if installing}<span class="muted text-sm" role="status"
        >You can leave this page meanwhile.</span
      >{/if}
  </div>
{/if}
{#if error}<p role="alert" class="text-sm text-[var(--danger)]">
    {error}
  </p>{/if}
{#if plan}<ManagerPlanDialog
    {plan}
    action="Install text recognition"
    onclose={() => (plan = null)}
    onconfirm={install}
  />{/if}
