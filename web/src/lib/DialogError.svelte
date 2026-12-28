<script lang="ts">
  /** Why the dialog is still open: beside its buttons, and read out. */
  let { message }: { message: string } = $props();
</script>

{#if message}<p role="alert" class="mt-3 text-sm text-[var(--danger)]">
    {message}
  </p>{/if}
