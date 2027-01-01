<script lang="ts">
  import { tick } from 'svelte';
  import { dialogBackdrop } from './dialog-backdrop';
  import DialogError from './DialogError.svelte';
  import OwnerChoice from './OwnerChoice.svelte';
  import { modalDialog } from './modal-dialog';

  let {
    models,
    listRead,
    listError,
    model = $bindable(),
    pitch = $bindable(),
    detector = $bindable(),
    indexRate = $bindable(),
    selected,
    marked,
    error,
    onselected,
    onmarked,
    onall,
    onclose
  }: {
    models: string[];
    /** False until the list has been read: nothing is not the same as unknown. */
    listRead: boolean;
    listError: string;
    model: string;
    pitch: number;
    detector: string;
    indexRate: number;
    selected: number;
    marked: number;
    /** Why a conversion was not started. */
    error: string;
    onselected: () => unknown;
    onmarked: () => unknown;
    onall: () => unknown;
    onclose: () => void;
  } = $props();

  let busy = $state(false);

  async function begin(start: () => unknown) {
    if (busy) return;
    const pressed = document.activeElement;
    busy = true;
    try {
      await start();
    } finally {
      busy = false;
      // A disabled button loses the focus, and with it the dialog its keys.
      await tick();
      if (document.activeElement === document.body)
        (pressed as HTMLElement | null)?.focus();
    }
  }
</script>

<dialog
  use:modalDialog={{
    onclose: () => {
      if (!busy) onclose();
    }
  }}
  aria-labelledby="rvc-conversion-title"
  class="rvc-dialog surface rounded-3xl p-6"
  use:dialogBackdrop={() => {
    if (!busy) onclose();
  }}
>
  <header class="flex items-start justify-between gap-4">
    <div>
      <h2 id="rvc-conversion-title" class="mt-1 text-xl font-semibold">
        RVC conversion
      </h2>
      <p class="muted mt-1 text-sm">
        Convert existing takes without changing their spoken text.
      </p>
    </div>
    <button class="action" disabled={busy} onclick={onclose}>Close</button>
  </header>
  <div class="mt-5 grid gap-4 sm:grid-cols-2">
    <OwnerChoice
      ><label class="text-sm font-semibold"
        >Model
        <select bind:value={model} class="input mt-1 w-full"
          ><option value="">Choose a model</option>{#each models as item}<option
              value={item}>{item}</option
            >{/each}</select
        >
      </label></OwnerChoice
    >
    <label class="text-sm font-semibold"
      >Pitch
      <input
        type="number"
        min="-24"
        max="24"
        bind:value={pitch}
        class="input mt-1 w-full"
      /></label
    >
    <label class="text-sm font-semibold"
      >Pitch detector
      <select bind:value={detector} class="input mt-1 w-full"
        ><option value="rmvpe">RMVPE</option><option value="harvest"
          >Harvest</option
        ><option value="crepe">CREPE</option><option value="pm">PM</option
        ></select
      >
    </label>
    <label class="text-sm font-semibold"
      >Index rate
      <input
        type="number"
        min="0"
        max="1"
        step="0.05"
        bind:value={indexRate}
        class="input mt-1 w-full"
      /></label
    >
  </div>
  {#if listError}
    <p class="mt-4 text-sm text-[var(--danger)]" role="alert">
      The list of RVC models could not be read. {listError}
    </p>
  {:else if listRead && !models.length}
    <p class="mt-4 text-sm text-[var(--danger)]">
      No RVC models are available. Add one in RVC management first.
    </p>
  {/if}
  <DialogError message={error} />
  <footer class="mt-6 flex flex-wrap items-center justify-between gap-3">
    <a href="/rvc" class="action">Manage models</a>
    <div class="flex flex-wrap justify-end gap-2" aria-busy={busy}>
      <button
        onclick={() => void begin(onselected)}
        disabled={busy || !selected || !model}
        class="action">Selected ({selected})</button
      >
      <button
        onclick={() => void begin(onmarked)}
        disabled={busy || !marked || !model}
        class="action">Marked ({marked})</button
      >
      <button
        onclick={() => void begin(onall)}
        disabled={busy || !model}
        class="action primary">Convert all</button
      >
    </div>
  </footer>
</dialog>

<style>
  /* The buttons of the Generation page. */
  .action {
    display: flex;
    align-items: center;
    gap: 0.35rem;
    border: 1px solid var(--line);
    border-radius: 0.55rem;
    padding: 0.4rem 0.6rem;
    font-size: 0.8125rem;
    font-weight: 700;
  }
  .action.primary {
    background: var(--action-bg);
    color: white;
  }
  .action.primary:hover {
    background: var(--action-hover);
  }
  .action:disabled {
    opacity: 0.35;
  }
  .rvc-dialog {
    width: min(42rem, calc(100vw - 2.5rem));
    max-height: 92vh;
    margin: auto;
    overflow-y: auto;
    color: var(--ink);
  }
  .rvc-dialog::backdrop {
    background: rgb(0 0 0 / 40%);
  }
</style>
