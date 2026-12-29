<script lang="ts">
  import { ApiError } from './api';
  import { errorMessage } from './errors';
  import { withEditsInside } from './settings-changes';
  import { ArrowRight, X } from '@lucide/svelte';
  import { sessionApi } from './domain-api';
  import type { OutcomePlan, SessionRecord } from './api-models';
  import { LANGUAGE_OPTIONS } from './settings-fields';
  import { modalFocus } from './modal-focus';
  import ChoiceDialog from './ChoiceDialog.svelte';
  import NarrationPlanSettings from './NarrationPlanSettings.svelte';

  let {
    sessionId,
    onclose,
    onsaved
  }: { sessionId: string; onclose: () => void; onsaved: () => void } = $props();
  let payload = $state<OutcomePlan | null>(null);
  let session = $state<SessionRecord | null>(null);
  let sourceLanguage = $state('auto');
  let targetLanguage = $state('en');
  let originalWorkflowKind =
    $state<SessionRecord['workflow_kind']>('audiobook');
  let error = $state('');
  let saving = $state(false);
  let narrationSettings = $state<{
    persist: () => Promise<void>;
    validate: () => void;
    changed: () => boolean;
  }>();
  const transformations = $derived(payload?.value?.transformations ?? {});
  const deliverables = $derived(payload?.value?.deliverables ?? {});
  const speechOptimizationEnabled = $derived(
    Boolean(
      transformations.llm_tts_document_optimization ||
      transformations.llm_tts_optimization
    )
  );
  const speechOptimizationTiming = $derived(
    transformations.llm_tts_document_optimization ? 'document' : 'generation'
  );

  function setSpeechOptimizationEnabled(enabled: boolean) {
    transformations.llm_tts_document_optimization =
      enabled && speechOptimizationTiming === 'document';
    transformations.llm_tts_optimization =
      enabled && speechOptimizationTiming === 'generation';
  }

  function setSpeechOptimizationTiming(timing: string) {
    transformations.llm_tts_document_optimization =
      speechOptimizationEnabled && timing === 'document';
    transformations.llm_tts_optimization =
      speechOptimizationEnabled && timing === 'generation';
  }

  function setTransformation(key: string, enabled: boolean) {
    const current = payload;
    if (!current) return;
    transformations[key] = enabled;
    if (key === 'translate' && enabled && transformations.generate_audio)
      current.value.inputs.generation = 'translation';
    if (key === 'generate_audio' && enabled && transformations.translate)
      current.value.inputs.generation = 'translation';
    if ((key === 'translate' || key === 'correct') && !enabled)
      takeInputsThatExist();
  }

  /** A step that is off gives nothing the next ones could work from. */
  function takeInputsThatExist() {
    const inputs = payload?.value.inputs;
    if (!inputs) return;
    const { correct, translate } = transformations;
    if (inputs.translation === 'correction' && !correct)
      inputs.translation = 'source';
    if (inputs.generation === 'correction' && !correct)
      inputs.generation = translate ? 'translation' : 'source';
    if (inputs.generation === 'translation' && !translate)
      inputs.generation = correct ? 'correction' : 'source';
  }

  /** Subtitles have no switches for speech, so none may stay on unseen. */
  function withoutSpeech() {
    deliverables.voiceover = false;
    transformations.generate_audio = false;
    transformations.rvc = false;
    transformations.deterministic_normalization = false;
    transformations.llm_tts_document_optimization = false;
    transformations.llm_tts_optimization = false;
  }

  function setWorkflowKind(kind: 'subtitles' | 'voiceover') {
    if (!payload?.value) return;
    payload.value.workflow_kind = kind;
    deliverables.audiobook = false;
    if (kind === 'subtitles') {
      deliverables.subtitles = true;
      withoutSpeech();
      payload.value.export = {
        ...(payload.value.export ?? {}),
        mode: 'subtitles',
        audio: 'preserve',
        subtitle_mode: 'none'
      };
    } else {
      deliverables.voiceover = true;
      transformations.generate_audio = true;
      if (transformations.translate)
        payload.value.inputs!.generation = 'translation';
      transformations.deterministic_normalization = true;
      payload.value.export = {
        ...(payload.value.export ?? {}),
        mode: 'media',
        audio: 'generated'
      };
    }
  }

  async function load() {
    [payload, session] = await Promise.all([
      sessionApi.outcome(sessionId),
      sessionApi.get(sessionId)
    ]);
    originalWorkflowKind = session.workflow_kind;
    payload.value.workflow_kind =
      payload.value.workflow_kind ?? session.workflow_kind;
    payload.value.inputs ??= {};
    sourceLanguage = session.source_language ?? 'auto';
    targetLanguage = session.target_language ?? 'en';
    openedWith = choices();
  }

  async function save() {
    const current = payload;
    if (!current) return;
    saving = true;
    let stored = false;
    try {
      narrationSettings?.validate();
      if (session)
        session = await sessionApi.update(sessionId, session.revision, {
          source_language: sourceLanguage,
          target_language: transformations.translate ? targetLanguage : null
        });
      const selectedWorkflowKind = String(
        current.value.workflow_kind ?? originalWorkflowKind
      );
      if (
        selectedWorkflowKind !== originalWorkflowKind &&
        ['subtitles', 'voiceover'].includes(selectedWorkflowKind)
      ) {
        const output = await sessionApi.settings(sessionId, 'output');
        const nextOutput =
          selectedWorkflowKind === 'subtitles'
            ? {
                ...output.override,
                export_mode: 'subtitles',
                audio_mode: 'preserve',
                subtitle_mode: 'none',
                subtitle_selection: 'source'
              }
            : {
                ...output.override,
                export_mode: 'media',
                audio_mode: 'mixed',
                subtitle_mode:
                  output.override?.subtitle_mode === 'burned'
                    ? 'burned'
                    : 'soft'
              };
        await sessionApi.saveSettings(
          sessionId,
          'output',
          output.revision,
          nextOutput
        );
      }
      const saved = await sessionApi.updateOutcome(
        sessionId,
        current.revision,
        {
          ...current.value,
          export: {
            ...(current.value.export ?? {}),
            target_language: targetLanguage
          }
        }
      );
      current.revision = saved.revision;
      stored = true;
      await narrationSettings?.persist();
      onsaved();
      onclose();
    } catch (caught) {
      error = errorMessage(caught);
      if (caught instanceof ApiError && caught.status === 409)
        await putOnNewValues();
      // The project moved on with what was stored; the next press starts from there.
      else if (stored)
        session = await sessionApi.get(sessionId).catch(() => session);
    } finally {
      saving = false;
    }
  }

  /**
   * Somebody else saved the workflow in the meantime. What was changed here is
   * put on top of the new values, so that the next press saves both.
   */
  async function putOnNewValues() {
    const [before, beforeSource, beforeTarget] = JSON.parse(openedWith);
    const mine = $state.snapshot(payload?.value ?? {});
    const mySource = sourceLanguage;
    const myTarget = targetLanguage;
    try {
      await load();
    } catch {
      /* The reason above is the one to show. */
      return;
    }
    if (!payload) return;
    payload.value = withEditsInside(
      $state.snapshot(payload.value),
      before,
      mine
    ) as typeof payload.value;
    // One choice in two switches: two people can have turned on one each.
    const merged = payload.value.transformations;
    if (merged?.llm_tts_document_optimization && merged.llm_tts_optimization) {
      const document = Boolean(
        (mine as typeof payload.value).transformations
          ?.llm_tts_document_optimization
      );
      merged.llm_tts_document_optimization = document;
      merged.llm_tts_optimization = !document;
    }
    if (payload.value.workflow_kind === 'subtitles') withoutSpeech();
    takeInputsThatExist();
    if (mySource !== beforeSource) sourceLanguage = mySource;
    if (myTarget !== beforeTarget) targetLanguage = myTarget;
    error =
      'This workflow was changed elsewhere in the meantime. The new values are shown with your changes. Look at them and save again.';
  }

  const choices = () =>
    JSON.stringify([payload?.value, sourceLanguage, targetLanguage]);
  let openedWith = '';
  let confirmClose = $state(false);
  function leave() {
    if (saving) return;
    if (
      (openedWith && choices() !== openedWith) ||
      narrationSettings?.changed()
    )
      confirmClose = true;
    else onclose();
  }

  load().catch((caught) => (error = errorMessage(caught)));
</script>

<div class="fixed inset-0 z-[70] grid place-items-center bg-black/40 p-5">
  <div
    use:modalFocus={{ onclose: leave }}
    class="surface flex max-h-[92vh] w-full max-w-3xl flex-col overflow-hidden rounded-3xl"
    role="dialog"
    aria-modal="true"
    aria-labelledby="workflow-customizer-title"
  >
    <div class="min-h-0 flex-1 overflow-y-auto p-7" inert={saving}>
      <header class="flex justify-between">
        <div>
          <h2
            id="workflow-customizer-title"
            class="mt-1 text-2xl font-semibold"
          >
            Choose transformations and deliverables
          </h2>
        </div>
        <button onclick={leave} aria-label="Close workflow customizer"
          ><X size={19} /></button
        >
      </header>
      {#if payload}
        {#if session?.workflow_kind !== 'audiobook'}
          <div class="mt-6 rounded-2xl border border-[var(--line)] p-5">
            <div class="section-label">Workspace type</div>
            <div class="mt-3 grid gap-3 sm:grid-cols-2">
              <button
                type="button"
                onclick={() => setWorkflowKind('subtitles')}
                class:active={payload.value.workflow_kind === 'subtitles'}
                class="workspace-kind"
                ><strong>Subtitles</strong><span
                  >SRT, VTT, or concatenated text; no voice or video controls.</span
                ></button
              ><button
                type="button"
                onclick={() => setWorkflowKind('voiceover')}
                class:active={payload.value.workflow_kind === 'voiceover'}
                class="workspace-kind"
                ><strong>Voiceover</strong><span
                  >Add speech generation, audio review, and rendered media
                  exports.</span
                ></button
              >
            </div>
          </div>
        {/if}
        <div class="mt-6 grid gap-3 sm:grid-cols-2">
          <label class="text-sm font-semibold"
            >Source language<select
              bind:value={sourceLanguage}
              class="input mt-1.5 w-full"
              >{#each LANGUAGE_OPTIONS as item}<option value={item.value}
                  >{item.label}</option
                >{/each}</select
            ></label
          >
          {#if transformations.translate}<label class="text-sm font-semibold"
              >Target language<select
                bind:value={targetLanguage}
                class="input mt-1.5 w-full"
                >{#each LANGUAGE_OPTIONS.filter((item) => item.value !== 'auto') as item}<option
                    value={item.value}>{item.label}</option
                  >{/each}</select
              ></label
            >{/if}
        </div>
        <div class="mt-7 grid gap-4 md:grid-cols-2">
          <div class="rounded-2xl border border-[var(--line)] p-5">
            <div class="section-label">Transformations</div>
            <div class="mt-4 space-y-3">
              {#each [{ key: 'transcribe', label: 'Transcribe media' }, { key: 'correct', label: 'Correct same-language subtitles' }, { key: 'translate', label: 'Translate' }, { key: 'deterministic_normalization', label: 'Deterministic speech normalization' }, { key: 'generate_audio', label: 'Generate speech' }, { key: 'rvc', label: 'Create RVC variants' }].filter((item) => payload?.value.workflow_kind !== 'subtitles' || !['deterministic_normalization', 'generate_audio', 'rvc'].includes(item.key)) as item}<label
                  class="flex items-start gap-3 text-sm"
                  ><input
                    type="checkbox"
                    checked={Boolean(transformations[item.key])}
                    onchange={(event) =>
                      setTransformation(item.key, event.currentTarget.checked)}
                    class="mt-1 accent-[var(--accent)]"
                  /><span>{item.label}</span></label
                >{/each}{#if payload.value.workflow_kind !== 'subtitles'}<div
                  class="rounded-xl border border-[var(--line)] p-3"
                >
                  <label class="flex items-start gap-3 text-sm"
                    ><input
                      type="checkbox"
                      checked={speechOptimizationEnabled}
                      onchange={(event) =>
                        setSpeechOptimizationEnabled(
                          event.currentTarget.checked
                        )}
                      class="mt-1 accent-[var(--accent)]"
                    /><span>Optimize text for speech</span></label
                  >{#if speechOptimizationEnabled}<select
                      value={speechOptimizationTiming}
                      onchange={(event) =>
                        setSpeechOptimizationTiming(event.currentTarget.value)}
                      class="input input-sm mt-3 w-full"
                      ><option value="document"
                        >Before generation · reviewable revision</option
                      ><option value="generation"
                        >During generation · final speech units</option
                      ></select
                    >{/if}
                </div>{/if}
            </div>
          </div>
          <div class="rounded-2xl border border-[var(--line)] p-5">
            <div class="section-label">Deliverables</div>
            <div class="mt-4 rounded-xl bg-[var(--accent-soft)] p-3 text-sm">
              <strong
                >{payload.value.workflow_kind === 'audiobook'
                  ? 'Audiobook audio'
                  : payload.value.workflow_kind === 'voiceover'
                    ? 'Voiceover / dubbed media'
                    : 'SRT, VTT, or plain text'}</strong
              >
              <p class="muted mt-1 text-xs">
                This primary deliverable follows the selected workspace type.
              </p>
            </div>
            {#if payload.value.workflow_kind === 'voiceover'}<label
                class="mt-4 flex items-start gap-3 text-sm"
                ><input
                  type="checkbox"
                  bind:checked={deliverables.subtitles}
                  class="mt-1 accent-[var(--accent)]"
                /><span>Also include subtitle files or tracks</span></label
              >{/if}{#if transformations.translate}<label
                class="mt-5 block text-sm font-semibold"
                >Translation input<select
                  bind:value={payload.value.inputs.translation}
                  class="input mt-1.5 w-full"
                  ><option value="source"
                    >Source / transcription directly</option
                  ><option
                    value="correction"
                    disabled={!transformations.correct}
                    >Corrected subtitles</option
                  ></select
                ></label
              >{/if}{#if transformations.generate_audio}<label
                class="mt-4 block text-sm font-semibold"
                >Generation input<select
                  bind:value={payload.value.inputs.generation}
                  class="input mt-1.5 w-full"
                  ><option value="source">Source text/subtitles</option><option
                    value="correction"
                    disabled={!transformations.correct}>Correction</option
                  ><option
                    value="translation"
                    disabled={!transformations.translate}>Translation</option
                  ></select
                ></label
              >{/if}
          </div>
        </div>
        {#if session?.workflow_kind === 'audiobook'}
          <div class="mt-5">
            <NarrationPlanSettings
              bind:this={narrationSettings}
              {sessionId}
              embedded
            />
          </div>
        {/if}
        <div class="mt-5 rounded-2xl bg-[var(--accent-soft)] p-5">
          <div class="section-label">Resolved pipeline</div>
          <div class="mt-3 flex flex-wrap items-center gap-2">
            {#each payload.pipeline as stage, index}<span
                class="rounded-lg bg-[var(--paper-strong)] px-3 py-2 text-sm font-semibold"
                >{stage.title}</span
              >{#if index < payload.pipeline.length - 1}<ArrowRight
                  size={15}
                />{/if}{/each}
          </div>
        </div>
      {/if}
    </div>
    {#if payload || error}
      <footer
        class="flex shrink-0 flex-wrap items-center justify-end gap-3 border-t border-[var(--line)] px-7 py-4"
      >
        {#if error}<p
            role="alert"
            class="min-w-0 flex-1 basis-60 text-sm text-[var(--danger)]"
          >
            {error}
          </p>{/if}
        <button
          onclick={onclose}
          class="rounded-xl border border-[var(--line)] px-4 py-2.5 text-sm font-semibold"
          >Cancel</button
        ><button
          onclick={save}
          disabled={saving || !payload}
          class="rounded-xl bg-[var(--action-bg)] px-4 py-2.5 text-sm font-semibold text-white"
          >{saving ? 'Saving…' : 'Save workflow'}</button
        >
      </footer>
    {/if}
  </div>
</div>

{#if confirmClose}<ChoiceDialog
    title="Close without saving?"
    description="The changes to the workflow have not been saved."
    cancelLabel="Keep editing"
    oncancel={() => (confirmClose = false)}
    choices={[{ label: 'Discard changes', primary: true, onselect: onclose }]}
  />{/if}

<style>
  .workspace-kind {
    display: flex;
    flex-direction: column;
    gap: 0.35rem;
    border: 1px solid var(--line);
    border-radius: 1rem;
    padding: 1rem;
    text-align: left;
  }
  .workspace-kind span {
    color: var(--muted);
    font-size: 0.8125rem;
    line-height: 1.45;
  }
  .workspace-kind.active {
    border-color: var(--accent);
    background: var(--accent-soft);
  }
</style>
