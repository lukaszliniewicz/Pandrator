<script lang="ts">
  import { Check, Copy } from '@lucide/svelte';

  let { text, label }: { text: string; label: string } = $props();
  let copied = $state(false);
  let byHand = $state(false);
  let box = $state<HTMLElement>();

  async function copy() {
    byHand = false;
    try {
      await navigator.clipboard.writeText(text);
      copied = true;
      window.setTimeout(() => (copied = false), 2500);
    } catch {
      // Without https a browser keeps the clipboard to itself.
      if (box) window.getSelection()?.selectAllChildren(box);
      byHand = true;
    }
  }
</script>

<div
  class="flex items-start gap-3 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] p-3"
>
  <pre
    bind:this={box}
    class="min-w-0 flex-1 overflow-x-auto whitespace-pre-wrap text-xs leading-relaxed [overflow-wrap:anywhere]"><code
      >{text}</code
    ></pre>
  <button
    class="btn btn-secondary btn-sm shrink-0"
    aria-label={`Copy ${label}`}
    onclick={() => void copy()}
    >{#if copied}<Check size={14} /> Copied{:else}<Copy size={14} /> Copy{/if}</button
  >
</div>
{#if byHand}<p class="muted mt-1 text-xs" role="status">
    It is selected. Copy it with your usual keyboard shortcut.
  </p>{/if}
