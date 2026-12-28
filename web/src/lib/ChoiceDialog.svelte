<script lang="ts">
  import { modalDialog } from './modal-dialog';

  type Choice = { label: string; onselect: () => void; primary?: boolean };

  let {
    title,
    description,
    choices,
    oncancel,
    cancelLabel = 'Cancel',
    busy = false,
    error = ''
  }: {
    title: string;
    description: string;
    choices: Choice[];
    oncancel: () => void;
    cancelLabel?: string;
    busy?: boolean;
    error?: string;
  } = $props();
  const id = $props.id();
</script>

<dialog
  use:modalDialog={{
    onclose: () => {
      if (!busy) oncancel();
    }
  }}
  role="alertdialog"
  aria-labelledby={`${id}-title`}
  aria-describedby={`${id}-description`}
  class="choice-dialog compact-confirmation"
>
  <h3 id={`${id}-title`} class="font-semibold">{title}</h3>
  <p id={`${id}-description`} class="muted mt-2 text-sm">{description}</p>
  {#if error}<p role="alert" class="mt-3 text-sm text-[var(--danger)]">
      {error}
    </p>{/if}
  <div class="mt-4 flex flex-wrap justify-end gap-2">
    <button class="btn btn-secondary" disabled={busy} onclick={oncancel}
      >{cancelLabel}</button
    >
    {#each choices as choice (choice.label)}<button
        class="btn"
        class:btn-primary={choice.primary}
        class:btn-secondary={!choice.primary}
        disabled={busy}
        onclick={choice.onselect}>{choice.label}</button
      >{/each}
  </div>
</dialog>

<style>
  .choice-dialog {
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
  .choice-dialog::backdrop {
    background: rgb(0 0 0 / 45%);
  }
</style>
