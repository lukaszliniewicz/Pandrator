<script lang="ts">
  import { BookOpen, Check, LoaderCircle, Users } from '@lucide/svelte';
  import { onMount } from 'svelte';
  import { apiJson } from './api';
  import { errorMessage } from './errors';
  import { invalidationBus, invalidates } from './invalidation';
  import { oneReading } from './one-reading';
  import GenerationCastPanel from './GenerationCastPanel.svelte';
  import type { CastDraftController } from './generation-controls';
  import type { SpeechPlanState } from './session-flow';
  import { notifySessionFlowChange } from './session-flow';

  type Setup = {
    mode: 'single_voice' | 'multi_voice';
    configuration_revision: string;
    workflow_kind: 'audiobook' | 'voiceover';
    legacy_voice_overrides: boolean;
    tts: { service: string; model: string; voice: string };
    segmentation?: { mode: string; target_chars: number; reason?: string };
  };
  let {
    sessionId,
    workflowKind,
    plan = null,
    busy = false,
    navigationManaged = false,
    initialCastOpen = false,
    castPanel = $bindable<CastDraftController | undefined>(),
    onchanged,
    onmode
  }: {
    sessionId: string;
    /** Known before the setup is: the card then has its full height at once. */
    workflowKind?: string;
    plan?: SpeechPlanState | null;
    busy?: boolean;
    navigationManaged?: boolean;
    initialCastOpen?: boolean;
    castPanel?: CastDraftController;
    onchanged: () => void | Promise<void>;
    onmode?: (mode: 'single_voice' | 'multi_voice') => void;
  } = $props();
  let setup = $state<Setup | null>(null);
  let pending = $state(false);
  let error = $state('');
  let helpOpen = $state(false);
  const draft = $derived(castPanel?.draftState());
  const kind = $derived(setup?.workflow_kind ?? workflowKind);
  const selected = $derived(
    plan?.items.find((item) => item.id === plan.selected_revision_id)
  );
  const path = $derived(
    `/sessions/${encodeURIComponent(sessionId)}/voice-setup`
  );
  let serial = 0;
  async function load() {
    const request = ++serial;
    try {
      const value = await apiJson<Setup>(path);
      if (request === serial) {
        setup = value;
        onmode?.(value.mode);
        error = '';
      }
    } catch (caught) {
      if (request === serial) error = errorMessage(caught);
    }
  }
  async function setMode(mode: Setup['mode']) {
    if (!setup || pending || draft?.dirty) return;
    pending = true;
    error = '';
    try {
      setup = await apiJson<Setup>(path, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          mode,
          expected_revision: setup.configuration_revision
        })
      });
      onmode?.(setup.mode);
      notifySessionFlowChange(sessionId);
      await onchanged();
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      pending = false;
    }
  }
  onMount(() => {
    void load();
    const readAgain = oneReading(load);
    const disconnect = invalidationBus.subscribe((batch) => {
      if (
        !pending &&
        (invalidates(batch, 'sessions', sessionId) ||
          invalidates(batch, 'workflow', sessionId))
      )
        void readAgain();
    });
    return () => {
      serial++;
      disconnect();
    };
  });
</script>

<section
  class="surface rounded-2xl border border-[var(--line)] p-4 sm:rounded-3xl sm:p-6"
  aria-label="Voices"
  id="voice-setup"
>
  <header class="flex items-start gap-3 sm:gap-4">
    <span
      class="grid size-11 shrink-0 place-items-center rounded-2xl bg-[var(--accent-soft)] text-[var(--accent)]"
      ><Users size={21} /></span
    >
    <div class="min-w-0 flex-1">
      <h2 class="text-lg font-semibold">Voices</h2>
      <p class="muted mt-1 text-sm">
        Choose one voice for everything, or assign voices to different speakers.
      </p>
    </div>
    {#if pending}<LoaderCircle
        class="animate-spin shrink-0"
        size={19}
        aria-label="Saving voice mode"
      />{/if}
  </header>
  {#if error}<p class="mt-4 text-sm text-[var(--danger)]" role="alert">
      {error} <button class="underline" onclick={load}>Refresh setup</button>
    </p>{/if}
  {#if setup || !error}
    <!-- The choices are on the page from the start, so that nothing below
         moves away from the pointer when the setup arrives. -->
    <fieldset
      disabled={!setup ||
        busy ||
        pending ||
        Boolean(draft?.dirty || draft?.blocked)}
      class="mt-5 grid gap-3 sm:grid-cols-2"
    >
      <legend class="sr-only">Voice mode</legend>
      {#each [{ value: 'single_voice' as const, title: kind === 'audiobook' ? 'One narrator' : 'One voice', detail: 'Use the project voice throughout.' }, { value: 'multi_voice' as const, title: 'Multiple voices', detail: 'Use source speakers, identify dialogue, or assign voices manually.' }] as choice}
        <label class="mode-option selection-tile">
          <input
            type="radio"
            name={`audiobook-mode-${sessionId}`}
            checked={setup?.mode === choice.value}
            onchange={() => setMode(choice.value)}
          />
          {#if choice.value === 'single_voice'}<BookOpen
              size={19}
            />{:else}<Users size={19} />{/if}
          <span
            ><strong>{choice.title}</strong><span
              class="muted block text-xs leading-relaxed mt-1"
              >{choice.detail}</span
            ></span
          >
        </label>
      {/each}
    </fieldset>
  {/if}
  {#if setup}
    {#if draft?.dirty}<p class="muted mt-2 text-xs">
        Save or discard the cast changes before switching voice mode.
      </p>{/if}
    {#if setup.mode === 'multi_voice'}
      <details
        data-testid="cast-help"
        bind:open={helpOpen}
        class="muted mt-5 rounded-xl border border-[var(--line)] p-3 text-sm"
      >
        <summary
          data-testid="cast-help-summary"
          class="cursor-pointer font-semibold text-[var(--ink)]"
          >How multiple voices work</summary
        >
        <ol class="steps mt-3" aria-label="Multiple-voice steps">
          <li>
            <span>1</span>
            <div>
              <strong>Prepare speech text</strong>
              <p>Finish any wording changes before identifying speakers.</p>
            </div>
          </li>
          <li>
            <span>2</span>
            <div>
              <strong>Identify speakers</strong>
              <p>
                Use existing labels, manual assignments, or speaker analysis.
              </p>
            </div>
          </li>
          <li>
            <span>3</span>
            <div>
              <strong>Assign voices</strong>
              <p>
                Choose the narrator, character voices and dialogue fallbacks.
              </p>
            </div>
          </li>
          <li>
            <span>4</span>
            <div>
              <strong>Review delivery</strong>
              <p>
                Add optional character defaults and text directions, review the
                plan, then generate.
              </p>
            </div>
          </li>
        </ol>
        <p class="mt-3 text-xs leading-relaxed">
          The spoken words stay unchanged. Extra delivery notes are optional and
          depend on the chosen model.
        </p>
      </details>
      <p class="muted my-4 text-sm">
        Label speakers and dialogue in
        <a
          class="underline"
          href={`/sessions/${encodeURIComponent(sessionId)}/speech`}
          >Speakers &amp; delivery</a
        >. Their cast voices are shared across this project. Speaker analysis
        can also propose the roster below.
      </p>
      <div id="characters-cast">
        <GenerationCastPanel
          bind:this={castPanel}
          {sessionId}
          service={setup.tts.service}
          model={setup.tts.model}
          sessionVoice={setup.tts.voice}
          standalone={true}
          initialOpen={initialCastOpen || setup.mode === 'multi_voice'}
          {navigationManaged}
          busy={busy || pending}
          onchanged={() => void onchanged()}
        />
      </div>
      {#if selected}<p class="muted mt-4 flex items-center gap-2 text-xs">
          {#if selected.reviewed}<Check
              size={15}
            />{/if}{selected.segment_count} speech blocks · {selected.reviewed
            ? 'Plan reviewed'
            : 'Plan needs review'}. Inspect voices and delivery in the
          <a
            class="underline"
            href={`/sessions/${encodeURIComponent(sessionId)}/generation?inspect=speech`}
            >Generation tab</a
          >.
        </p>{/if}
    {:else}<p class="muted mt-4 text-sm">
        {setup.tts.voice
          ? `Project voice: ${setup.tts.voice}`
          : 'Choose the project voice in Voice & audio.'}
        <a
          class="underline underline-offset-2"
          href={`/sessions/${encodeURIComponent(sessionId)}/voice`}
          >Choose voice</a
        >
      </p>{/if}
    {#if setup.legacy_voice_overrides && setup.mode === 'single_voice'}
      <p class="muted mt-4 text-sm">
        This older project may have individual voice overrides.
      </p>
      <button
        class="btn mt-2"
        disabled={busy || pending || Boolean(draft?.dirty)}
        onclick={() => setMode('single_voice')}>Use one voice throughout</button
      >
    {/if}
  {:else if !error}<p class="muted mt-4 text-sm" role="status">
      Loading voice setup…
    </p>{:else}<p class="muted mt-4 text-xs">
      This also decides which voice controls Generation shows. Narration length
      and delivery are prepared in Speech plan below.
    </p>{/if}
  {#if kind === 'voiceover'}<p class="muted mt-4 text-xs">
      Speaker turns keep their original timing windows. Speech optimization and
      delivery directions are optional.
    </p>{/if}
</section>

<style>
  .mode-option {
    display: flex;
    gap: 0.7rem;
    align-items: start;
    border-radius: 0.8rem;
    padding: 1rem;
  }
  .mode-option strong {
    font-size: 0.85rem;
  }
  .steps {
    display: grid;
    gap: 0.9rem;
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
  .steps li {
    display: flex;
    gap: 0.6rem;
    font-size: 0.8rem;
  }
  .steps li > span {
    display: grid;
    place-items: center;
    width: 1.6rem;
    height: 1.6rem;
    flex-shrink: 0;
    border: 1px solid var(--line);
    border-radius: 50%;
    color: var(--accent);
    font-size: 0.8125rem;
    font-weight: 700;
  }
  .steps p {
    color: var(--muted);
    font-size: 0.8125rem;
    line-height: 1.5;
    margin-top: 0.25rem;
  }
  @media (max-width: 620px) {
    .steps {
      grid-template-columns: 1fr;
    }
  }
</style>
