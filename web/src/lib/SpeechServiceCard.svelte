<script lang="ts">
  import {
    CircleAlert,
    CircleCheck,
    CircleDashed,
    KeyRound,
    LoaderCircle
  } from '@lucide/svelte';
  import type { TtsService } from './api-models';
  import { appState } from './app-state.svelte';
  import { checkedLabel, speechServiceState } from './speech-service-state';

  let {
    service,
    removable,
    isDefault,
    testing,
    working,
    canTest,
    onsettings,
    ondefault,
    ontest,
    onremove,
    onruntime,
    onelsewhere,
    onmanager
  }: {
    service: TtsService;
    /** Somebody has set it up; otherwise it only comes with Pandrator. */
    removable: boolean;
    isDefault: boolean;
    testing: boolean;
    /** Something about the services is being saved. */
    working: boolean;
    canTest: boolean;
    onsettings: () => void;
    ondefault: () => void;
    ontest: () => void;
    onremove: () => void;
    onruntime: (action: 'start' | 'stop') => void;
    /** Another address than the Manager's. */
    onelsewhere: () => void;
    onmanager: () => void;
  } = $props();

  const state = $derived(speechServiceState(service));
  const managed = $derived(service.connection_mode === 'managed_local');
  const localState = $derived(service.manager_component_state ?? 'unknown');
  const can = (action: string) =>
    Boolean(service.manager_supported_actions?.includes(action));
  const health = $derived(service.manager_service?.health?.state ?? 'stopped');
  const voices = $derived(
    new Set([...(service.voices ?? []), ...(service.live_voices ?? [])]).size
  );
  const count = (number: number, one: string) =>
    `${number} ${one}${number === 1 ? '' : 's'}`;
  const contents = $derived(
    [
      count(service.models?.length ?? 0, 'model'),
      voices ? count(voices, 'voice') : '',
      service.default_model ? `uses ${service.default_model}` : '',
      service.manager_component_id
        ? `local copy ${localState === 'present' ? (health === 'degraded' ? 'slow to answer' : health) : localState}`
        : ''
    ]
      .filter(Boolean)
      .join(' · ')
  );
</script>

<article
  aria-labelledby={`speech-service-${service.id}`}
  class="flex flex-col rounded-2xl border border-[var(--line)] p-4"
>
  <div class="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
    <h4
      id={`speech-service-${service.id}`}
      class="min-w-0 break-words font-semibold"
    >
      {service.name}{#if isDefault}<span
          class="ml-2 rounded-md bg-[var(--accent-soft)] px-1.5 py-0.5 text-xs font-semibold text-[var(--accent)]"
          >Default</span
        >{/if}
    </h4>
    <span role="status" class="inline-flex items-center gap-1.5 text-xs">
      {#if testing}<LoaderCircle size={14} class="animate-spin" /> Testing…
      {:else if state.kind === 'connected'}<CircleCheck
          size={14}
          class="text-[var(--success)]"
        /> Answered at {checkedLabel(state.checkedAt)}
      {:else if state.kind === 'failed'}<CircleAlert
          size={14}
          class="text-[var(--danger)]"
        /> Does not answer
      {:else if state.kind === 'key'}<KeyRound
          size={14}
          class="text-[var(--warning)]"
        /> Needs a key
      {:else}<CircleDashed size={14} class="muted" />
        <span class="muted">Not tested</span>{/if}
    </span>
  </div>
  <p class="muted mt-1 break-all text-xs">{service.api_base}</p>
  <p class="muted mt-2 text-xs">{contents}</p>
  {#if state.kind === 'failed' && state.reason && !testing}<p
      class="mt-2 break-words text-xs text-[var(--danger)]"
    >
      {state.reason}
    </p>{:else if service.voice_catalogue_warning}<p class="muted mt-2 text-xs">
      {service.voice_catalogue_warning}
    </p>{/if}
  {#if service.description}<p class="muted mt-2 text-xs">
      {service.description}
    </p>{/if}
  <div class="mt-auto flex flex-wrap gap-2 pt-3">
    <button
      class="btn btn-sm {state.kind === 'key'
        ? 'btn-primary'
        : 'btn-secondary'}"
      onclick={onsettings}
      >{state.kind === 'key' ? 'Enter the key' : 'Settings'}</button
    >
    <button
      class="btn btn-sm btn-secondary"
      aria-busy={testing}
      disabled={!canTest || state.kind === 'key'}
      onclick={ontest}>Test</button
    >
    {#if service.supports_prebuilt_voices}<a
        href={`/voices?view=prebuilt&service=${encodeURIComponent(service.id)}`}
        class="btn btn-sm btn-secondary">Voices</a
      >{/if}
    {#if !isDefault && state.kind !== 'key'}<button
        class="btn btn-sm btn-secondary"
        disabled={working}
        onclick={ondefault}>Make default</button
      >{/if}
    {#if appState.isAdministrator && service.manager_available && service.manager_component_id}
      {#if (['absent', 'unknown'].includes(localState) && can('install')) || (localState === 'degraded' && can('repair'))}
        <a
          class="btn btn-sm btn-secondary"
          href={`/providers?tab=speech&speech=local#component-${service.manager_component_id}`}
          >{localState === 'degraded'
            ? 'Repair the local copy'
            : 'Install on this computer'}</a
        >
      {:else if localState === 'present'}
        <button
          class="btn btn-sm btn-secondary"
          disabled={working}
          onclick={() =>
            onruntime(service.manager_service?.process ? 'stop' : 'start')}
          >{service.manager_service?.process
            ? 'Stop the local copy'
            : 'Start the local copy'}</button
        >
      {/if}
    {/if}
    {#if managed}<button
        class="btn btn-sm btn-secondary"
        disabled={working}
        onclick={onelsewhere}>Use another address…</button
      >{:else if service.manager_available && localState === 'present'}<button
        class="btn btn-sm btn-secondary"
        disabled={working}
        onclick={onmanager}>Use the Manager's again</button
      >{/if}
    {#if removable}<button
        class="btn btn-sm btn-secondary text-[var(--danger)]"
        disabled={working}
        onclick={onremove}>Remove</button
      >{/if}
  </div>
</article>
