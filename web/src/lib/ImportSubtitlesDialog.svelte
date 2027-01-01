<script lang="ts">
  import { createId } from './api';
  import { readCaptionFile } from './caption-file';
  import DialogError from './DialogError.svelte';
  import { sessionApi } from './domain-api';
  import { errorMessage } from './errors';
  import { modalDialog } from './modal-dialog';
  import { notifySessionFlowChange } from './session-flow';
  import {
    checkImport,
    type CheckedImport,
    type ImportedText
  } from './subtitle-import';

  let {
    sessionId,
    language,
    onclose
  }: {
    sessionId: string;
    /** The language of the translation, by its name. */
    language: string;
    onclose: () => void;
  } = $props();
  const id = $props.id();
  let files = $state<FileList | null>(null);
  let holds = $state<ImportedText>('translation');
  let checking = $state(false);
  let checked = $state.raw<CheckedImport | null>(null);
  let importing = $state(false);
  let error = $state('');
  let latest = 0;
  let key = '';

  async function check() {
    const file = files?.[0];
    const request = ++latest;
    checked = null;
    error = '';
    checking = Boolean(file);
    if (!file) return;
    try {
      const found = await checkImport(
        sessionId,
        await readCaptionFile(file),
        holds
      );
      if (request !== latest) return;
      checked = found;
      key = createId();
    } catch (caught) {
      if (request === latest) error = errorMessage(caught);
    } finally {
      if (request === latest) checking = false;
    }
  }

  async function importFile() {
    if (!checked || importing) return;
    importing = true;
    error = '';
    try {
      await sessionApi.saveSubtitleReview(
        sessionId,
        checked.stage,
        checked.body,
        key
      );
      notifySessionFlowChange(sessionId);
      onclose();
    } catch (caught) {
      const message = errorMessage(caught);
      // Something else may have changed the text: look again at what is there.
      await check();
      error = message;
    } finally {
      importing = false;
    }
  }
</script>

<dialog
  use:modalDialog={{
    onclose: () => {
      if (!importing) onclose();
    }
  }}
  aria-labelledby={`${id}-title`}
  class="import-dialog"
>
  <h3 id={`${id}-title`} class="font-semibold">Import subtitles</h3>
  <label class="mt-4 block text-sm font-semibold"
    >Subtitle file<input
      type="file"
      accept=".srt,.vtt,text/vtt,application/x-subrip"
      bind:files
      onchange={check}
      disabled={importing}
      class="input mt-2 block w-full"
    /></label
  >
  <fieldset class="mt-4 space-y-2 text-sm" disabled={importing}>
    <legend class="font-semibold">This file is</legend>
    <label class="flex items-center gap-2"
      ><input
        type="radio"
        name={`${id}-holds`}
        value="source"
        bind:group={holds}
        onchange={check}
      />the source text</label
    >
    <label class="flex items-center gap-2"
      ><input
        type="radio"
        name={`${id}-holds`}
        value="translation"
        bind:group={holds}
        onchange={check}
      />the translation into {language}</label
    >
  </fieldset>
  <div role="status" class="mt-4 min-h-36 space-y-2 text-sm">
    {#if checking}
      <p class="muted">Reading the file…</p>
    {:else if checked}
      <p>
        {checked.captions === 1
          ? '1 caption.'
          : `${checked.captions} captions.`}
        {#if checked.stage === 'translation' && !checked.misfits.length}All of
          them fit the source text.{/if}
      </p>
      {#each checked.misfits as misfit (misfit)}<p>{misfit}</p>{/each}
      {#if checked.replaces}<p>
          {checked.stage === 'translation'
            ? `This replaces the translation into ${language} that is there now (${checked.replaces === 1 ? '1 caption' : `${checked.replaces} captions`}).`
            : `This replaces the source text of ${language} that is there now (${checked.replaces === 1 ? '1 caption' : `${checked.replaces} captions`}). Other languages keep theirs.`}
          What was made from it is then out of date. The old text stays under Subtitles
          as an earlier version.
        </p>{/if}
    {/if}
  </div>
  <DialogError message={error} />
  <div class="mt-5 flex flex-wrap justify-end gap-2">
    <button class="btn btn-secondary" disabled={importing} onclick={onclose}
      >Cancel</button
    ><button
      class="btn btn-primary"
      disabled={!checked || importing}
      onclick={importFile}>{importing ? 'Importing…' : 'Import'}</button
    >
  </div>
</dialog>

<style>
  .import-dialog {
    width: min(32rem, calc(100vw - 2rem));
    max-height: calc(100dvh - 2rem);
    margin: auto;
    padding: 1.25rem;
    overflow: auto;
    border: 1px solid var(--line);
    border-radius: 1rem;
    background: var(--paper);
    color: var(--ink);
  }
  .import-dialog::backdrop {
    background: rgb(0 0 0 / 45%);
  }
</style>
