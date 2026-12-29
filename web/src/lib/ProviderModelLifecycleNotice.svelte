<script lang="ts">
  import type { ProviderModelLifecycle } from './api-models';

  let { lifecycle }: { lifecycle: ProviderModelLifecycle | undefined } =
    $props();
  const mayBeGone = $derived(
    Boolean(
      lifecycle?.shutdown_is_earliest &&
      lifecycle.shutdown_date &&
      lifecycle.shutdown_date <= new Date().toISOString().slice(0, 10)
    )
  );
  function dateLabel(value: string) {
    return new Date(`${value}T00:00:00Z`).toLocaleDateString('en-GB', {
      day: 'numeric',
      month: 'long',
      year: 'numeric',
      timeZone: 'UTC'
    });
  }
</script>

{#if lifecycle}
  <aside
    aria-label="Model lifecycle"
    class="mt-4 rounded-xl border border-[var(--warning)]/40 bg-[var(--warning-soft)] p-4 text-sm"
  >
    <p class="font-semibold">
      {lifecycle.status === 'shut_down'
        ? 'The provider no longer offers this model'
        : 'Provider has deprecated this model'}
    </p>
    <p class="mt-1">
      {#if lifecycle.status === 'shut_down' && lifecycle.shutdown_date}
        Its shutdown date was {dateLabel(lifecycle.shutdown_date)}, so new
        speech is expected to fail. Finished audio is not affected.
      {:else if mayBeGone && lifecycle.shutdown_date}
        The provider may have shut it down already: it gave {dateLabel(
          lifecycle.shutdown_date
        )} as the earliest date.
      {:else if lifecycle.shutdown_date}
        Scheduled shutdown: {dateLabel(
          lifecycle.shutdown_date
        )}{lifecycle.shutdown_is_earliest ? ' at the earliest' : ''}.
      {:else}
        An exact shutdown date is not listed for this model.
      {/if}
      Saved project settings stay unchanged until you choose another model.
    </p>
    {#if lifecycle.replacement_model_ids.length}
      <p class="mt-2 break-words">
        Provider suggestions: {lifecycle.replacement_model_ids.join(', ')}.
        {#if lifecycle.migration_kind === 'different_api'}
          They use a different API and may not read your text word for word, so
          Pandrator does not offer them. Choose another speech service to
          continue.
        {:else}
          Choose a replacement explicitly using the Model field.
        {/if}
      </p>
    {/if}
    <a
      class="mt-2 inline-block font-semibold text-[var(--accent)]"
      href={lifecycle.source_url}
      target="_blank"
      rel="noreferrer external">Provider lifecycle information</a
    >
  </aside>
{/if}
