<script lang="ts">
  import { Play, RefreshCw, X } from '@lucide/svelte';
  import type {
    StageAudioImpact,
    StageRerunImpact,
    StageSettingsMismatch,
    WorkflowStage
  } from './api-models';
  import { artifactRoleLabel } from './artifact-display';
  import { modalFocus } from './modal-focus';
  import { changedBlockSettings } from './narration-block-settings';

  type PendingRun = {
    stage: WorkflowStage;
    impact: StageRerunImpact;
    // The blocks a run would leave without audio are still being counted.
    countingAudio: boolean;
  };

  type PendingMismatch = {
    stage: WorkflowStage;
    mismatches: StageSettingsMismatch['mismatches'];
  };

  let {
    pendingRun,
    pendingMismatch,
    onclose,
    onrerun,
    onreuse,
    onrefresh
  }: {
    pendingRun: PendingRun | null;
    pendingMismatch: PendingMismatch | null;
    onclose: () => void;
    onrerun: (stage: WorkflowStage) => void | Promise<void>;
    onreuse: (pending: PendingMismatch) => void | Promise<void>;
    onrefresh: (pending: PendingMismatch) => void | Promise<void>;
  } = $props();

  const mismatchFieldLabel = (field: string) =>
    ({
      backend: 'backend',
      target_language: 'target language',
      model: 'model',
      reasoning_effort: 'reasoning level',
      instructions: 'guidance',
      correction_style: 'correction style',
      char_limit: 'characters per batch',
      max_segments_per_batch: 'segments per batch',
      llm_concurrent_calls: 'parallel requests',
      web_research: 'web research',
      glossary: 'glossary'
    })[field] ?? field.replaceAll('_', ' ');

  const mismatchStageLabel = (key: string) =>
    ({
      clean_source: 'Source cleanup',
      transcribe: 'Transcription',
      correct: 'Correction',
      translate: 'Translation',
      optimize_tts: 'Speech optimization',
      prepare_text: 'Text preparation'
    })[key] ?? key.replaceAll('_', ' ');

  const mismatchReasonLabel = (reason: string) =>
    ({
      settings_changed:
        'Processing settings changed since this text was created.',
      settings_unverifiable:
        'This result has no comparable settings record. Pandrator cannot tell whether it needs updating.',
      source_lineage_changed:
        'This text was produced from a different source or earlier selected text.'
    })[reason] ?? reason.replaceAll('_', ' ');

  const plural = (count: number, word: string) =>
    `${count} ${word}${count === 1 ? '' : 's'}`;

  function audioImpactText(impact: StageAudioImpact) {
    if (!impact.available)
      return `The blocks that would lose their audio could not be counted: ${impact.reason.replace(/[.!?]?$/, '.')} You can still run it.`;
    const withAudio = impact.blocks_with_audio;
    const losing = impact.blocks_losing_audio;
    const sameWords = impact.blocks_same_words;
    if (!withAudio) return 'No block has audio yet, so none would lose it.';
    if (!losing) return `Every block with audio (${withAudio}) would keep it.`;
    const written = `of the ${plural(withAudio, 'block')} with audio would be written again`;
    if (sameWords === losing)
      return `${losing} ${written} with the same words. The audio is kept where it still fits.`;
    return `Up to ${losing} ${written} and ${losing === 1 ? 'needs' : 'need'} new audio.${
      sameWords
        ? ` ${sameWords} of them will have the same words, and the audio is kept where it still fits.`
        : ''
    }`;
  }

  function changedSetting(
    mismatch: StageSettingsMismatch['mismatches'][number],
    field: string
  ) {
    const label = mismatchFieldLabel(field);
    if (
      !mismatch.stored ||
      !mismatch.current ||
      ['instructions', 'glossary', 'web_research'].includes(field)
    )
      return `${label} changed`;
    const before = mismatch.stored[field];
    const after = mismatch.current[field];
    if (typeof before === 'object' || typeof after === 'object')
      return `${label} changed`;
    const display = (value: unknown) =>
      value === undefined
        ? 'not recorded'
        : value === ''
          ? 'default'
          : typeof value === 'boolean'
            ? value
              ? 'on'
              : 'off'
            : String(value);
    return `${label}: ${display(before)} → ${display(after)}`;
  }
</script>

{#if pendingRun}
  <div
    class="fixed inset-0 z-[75] grid place-items-center bg-black/40 p-5 backdrop-blur-sm"
    role="presentation"
    onclick={(event) => event.target === event.currentTarget && onclose()}
  >
    <!-- svelte-ignore a11y_no_noninteractive_element_to_interactive_role -->
    <section
      use:modalFocus={{ onclose }}
      class="surface max-h-[94vh] w-full max-w-lg overflow-y-auto rounded-[1.7rem] p-7"
      role="dialog"
      aria-modal="true"
      aria-labelledby="rerun-title"
    >
      <div class="flex items-start justify-between gap-4">
        <div>
          <h2 id="rerun-title" class="mt-1 text-2xl font-semibold">
            Run {pendingRun.stage.title.toLowerCase()} again?
          </h2>
        </div>
        <button
          onclick={onclose}
          aria-label="Close rerun confirmation"
          class="rounded-lg p-2"><X size={19} /></button
        >
      </div>
      <p class="muted mt-4 text-sm leading-relaxed">
        A new immutable result will be created and selected only after the run
        succeeds. The current version and all work based on it remain saved in
        history.
      </p>
      {#if pendingRun.stage.key === 'prepare_text'}
        <p class="mt-3 text-sm leading-relaxed">
          Corrections you made to speech blocks and reviewed spoken forms are
          kept where the source text has not changed, unless the source supplies
          its own spoken form or speech markup. Manual pauses are not carried
          into the new version.
        </p>
      {/if}
      {#if pendingRun.impact.dependent_selections?.length}
        <div
          class="mt-4 rounded-xl border border-[var(--warning)]/40 bg-[var(--warning-soft)] p-4 text-sm"
        >
          <strong>Selections that will need a compatible new version</strong>
          <div class="mt-2 flex flex-wrap gap-2">
            {#each pendingRun.impact.dependent_selections as dependent}
              <span
                class="rounded-full bg-[var(--paper-strong)] px-2.5 py-1 text-xs font-semibold"
              >
                {artifactRoleLabel(dependent.role)}
              </span>
            {/each}
          </div>
        </div>
      {/if}
      {#if pendingRun.impact.descendant_total}
        <p class="muted mt-4 text-xs">
          {pendingRun.impact.descendant_total} dependent artifact{pendingRun
            .impact.descendant_total === 1
            ? ''
            : 's'}, including audio takes and exports where applicable, will
          remain available on the earlier path.
        </p>
      {/if}
      {#if pendingRun.countingAudio || pendingRun.impact.audio_impact}
        <p
          class="muted mt-4 text-sm"
          data-testid="rerun-audio-impact"
          aria-live="polite"
        >
          {pendingRun.impact.audio_impact
            ? audioImpactText(pendingRun.impact.audio_impact)
            : 'Counting the blocks that would lose their audio…'}
        </p>
      {/if}
      <div class="mt-6 flex justify-end gap-2">
        <button
          onclick={onclose}
          class="rounded-xl border border-[var(--line)] px-4 py-2.5 text-sm font-semibold"
          >Cancel</button
        >
        <button
          onclick={() => onrerun(pendingRun.stage)}
          class="flex items-center gap-2 rounded-xl bg-[var(--action-bg)] px-4 py-2.5 text-sm font-semibold text-white"
        >
          <Play size={16} />
          {pendingRun.countingAudio
            ? 'Run without waiting for the count'
            : 'Run and switch when ready'}
        </button>
      </div>
    </section>
  </div>
{/if}

{#if pendingMismatch}
  <div
    class="fixed inset-0 z-[75] grid place-items-center bg-black/40 p-5 backdrop-blur-sm"
    role="presentation"
    onclick={(event) => event.target === event.currentTarget && onclose()}
  >
    <!-- svelte-ignore a11y_no_noninteractive_element_to_interactive_role -->
    <section
      use:modalFocus={{
        onclose,
        initialFocus: '[data-generate-selected-text]'
      }}
      class="surface max-h-[90vh] w-full max-w-xl overflow-y-auto rounded-[1.7rem] p-7"
      role="dialog"
      aria-modal="true"
      aria-labelledby="mismatch-title"
      style:background="var(--paper-strong)"
    >
      <div class="flex items-start justify-between gap-4">
        <div>
          <h2 id="mismatch-title" class="mt-1 text-2xl font-semibold">
            Generate with the selected text?
          </h2>
        </div>
        <button
          onclick={onclose}
          aria-label="Close settings change prompt"
          class="rounded-lg p-2"><X size={19} /></button
        >
      </div>
      <p class="muted mt-4 text-sm leading-relaxed">
        Your selected text is available for generation. The checks below concern
        how that text was prepared. Generate with it using the current speech
        settings, or refresh the earlier steps first to apply their current
        settings.
      </p>
      <p class="mt-3 text-sm leading-relaxed">
        Refreshing prepares the speech blocks again from the new text.
        Corrections you made to them and reviewed spoken forms are kept where
        that text is the same, unless it supplies its own spoken form or speech
        markup. Manual pauses stay in the current version, in history.
      </p>
      <div class="mt-4 space-y-2">
        {#each pendingMismatch.mismatches as mismatch}
          <div
            class="rounded-xl border border-[var(--warning)]/40 bg-[var(--warning-soft)] p-4 text-sm"
          >
            <strong>{mismatchStageLabel(mismatch.stage)}</strong>
            {#if mismatch.reasons?.length}
              {#each mismatch.reasons as reason}
                <p class="muted mt-1 text-sm">{mismatchReasonLabel(reason)}</p>
              {/each}
            {:else if !mismatch.changed_fields?.length}
              <p class="muted mt-1 text-sm">
                Pandrator could not confirm that this result matches the current
                setup.
              </p>
            {/if}
            {#if mismatch.stage === 'prepare_text' && mismatch.changed_fields?.length}
              <p class="mt-2 text-xs">
                Changed since: {changedBlockSettings(mismatch.changed_fields)}
              </p>
            {:else if mismatch.changed_fields?.length}
              <ul class="mt-2 list-inside list-disc space-y-1 text-xs">
                {#each mismatch.changed_fields as field}
                  <li>{changedSetting(mismatch, field)}</li>
                {/each}
              </ul>
            {/if}
          </div>
        {/each}
      </div>
      <div class="mt-6 flex flex-wrap justify-end gap-2">
        <button
          onclick={onclose}
          class="rounded-xl border border-[var(--line)] px-4 py-2.5 text-sm font-semibold"
          >Cancel</button
        >
        <button
          onclick={() => onrefresh(pendingMismatch)}
          class="flex items-center gap-2 rounded-xl border border-[var(--line)] px-4 py-2.5 text-sm font-semibold"
        >
          <RefreshCw size={16} /> Refresh text first
        </button>
        <button
          data-generate-selected-text
          onclick={() => onreuse(pendingMismatch)}
          class="flex items-center gap-2 rounded-xl bg-[var(--action-bg)] px-4 py-2.5 text-sm font-semibold text-white"
        >
          <Play size={16} /> Generate with selected text
        </button>
      </div>
    </section>
  </div>
{/if}
