<script lang="ts">
  /** What went wrong, cut after a few lines when a program had a lot to say. */
  let { text }: { text: string } = $props();
  let whole = $state(false);
  const long = $derived(text.length > 320 || text.split('\n').length > 4);
</script>

<span
  class="whitespace-pre-line [overflow-wrap:anywhere]"
  class:line-clamp-4={long && !whole}>{text}</span
>{#if long}<button
    type="button"
    class="mt-1 font-semibold underline underline-offset-2"
    aria-expanded={whole}
    onclick={() => (whole = !whole)}>{whole ? 'Show less' : 'Show all'}</button
  >{/if}
