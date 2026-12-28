<script lang="ts">
  import { page } from '$app/state';
</script>

<svelte:head><title>Page not shown · Pandrator</title></svelte:head>

<div class="mx-auto max-w-xl py-16" role="alert">
  <h1 class="text-2xl font-semibold">
    {page.status === 404
      ? 'There is no page at this address'
      : 'This page could not be opened'}
  </h1>
  <p class="muted mt-3">
    {page.status === 404
      ? 'The link may be old, or the project may have been deleted.'
      : 'Pandrator may have been updated or restarted while this window was open. Your projects are not affected.'}
  </p>
  <div class="mt-6 flex flex-wrap gap-2">
    {#if page.status !== 404}<button
        class="btn btn-primary"
        onclick={() => location.reload()}>Try again</button
      >{/if}
    <a class="btn btn-secondary" href="/">Home</a>
  </div>
  {#if page.status !== 404 && page.error?.message}<p
      class="muted mt-6 break-words text-xs"
    >
      {page.error.message}
    </p>{/if}
</div>
