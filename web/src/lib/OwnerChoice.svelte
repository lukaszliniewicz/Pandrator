<script lang="ts">
  import type { Snippet } from 'svelte';
  import { guestInProject } from './owner-choices';

  /** A choice of the project's owner: a guest sees it and cannot change it. */
  let {
    children,
    when = true
  }: {
    children: Snippet;
    /** False for a setting that anybody may change. */
    when?: boolean;
  } = $props();
  const held = $derived(when && guestInProject());
</script>

{#if held}<fieldset disabled class="m-0 min-w-0 border-0 p-0">
    {@render children()}
    <p class="muted mt-1 text-xs font-normal">
      Chosen by the owner of this project.
    </p>
  </fieldset>{:else}{@render children()}{/if}
