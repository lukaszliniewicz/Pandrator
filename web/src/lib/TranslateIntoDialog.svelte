<script lang="ts">
  import LanguageSelect from './LanguageSelect.svelte';
  import { errorMessage } from './errors';
  import { languageLabel, translatesNothing } from './language-registry';
  import { modalDialog } from './modal-dialog';

  let {
    source,
    onchoose,
    oncancel
  }: {
    source: string;
    onchoose: (language: string) => Promise<void>;
    oncancel: () => void;
  } = $props();
  const id = $props.id();
  let target = $state('');
  let busy = $state(false);
  let error = $state('');
  const same = $derived(translatesNothing(source, target));

  async function choose() {
    if (!target || same || busy) return;
    busy = true;
    error = '';
    try {
      await onchoose(target);
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      busy = false;
    }
  }
</script>

<dialog
  use:modalDialog={{
    onclose: () => {
      if (!busy) oncancel();
    }
  }}
  aria-labelledby={`${id}-title`}
  class="translate-dialog"
>
  <h3 id={`${id}-title`} class="font-semibold">Translate into</h3>
  <p class="muted mb-4 mt-2 text-sm">
    {source && source !== 'auto'
      ? `The source is in ${languageLabel(source)}. `
      : ''}The language model you have set up gets the whole text.
  </p>
  <LanguageSelect
    label="Target language"
    bind:value={target}
    allowCustom
    disabled={busy}
  />
  {#if same}<p class="mt-3 text-sm text-[var(--danger)]" role="alert">
      The source is already in this language. Choose another one.
    </p>{/if}
  {#if error}<p class="mt-3 text-sm text-[var(--danger)]" role="alert">
      {error}
    </p>{/if}
  <div class="mt-5 flex flex-wrap justify-end gap-2">
    <button class="btn btn-secondary" disabled={busy} onclick={oncancel}
      >Cancel</button
    ><button
      class="btn btn-primary"
      disabled={!target || same || busy}
      onclick={choose}>{busy ? 'Starting…' : 'Translate'}</button
    >
  </div>
</dialog>

<style>
  .translate-dialog {
    width: min(28rem, calc(100vw - 2rem));
    max-height: calc(100dvh - 2rem);
    margin: auto;
    padding: 1.25rem;
    overflow: auto;
    border: 1px solid var(--line);
    border-radius: 1rem;
    background: var(--paper);
    color: var(--ink);
  }
  .translate-dialog::backdrop {
    background: rgb(0 0 0 / 45%);
  }
</style>
