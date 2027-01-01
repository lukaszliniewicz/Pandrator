<script lang="ts">
  import { Bot, LoaderCircle } from '@lucide/svelte';
  import { onMount } from 'svelte';
  import {
    assistantWorkApi,
    assistantWorkState,
    assistantWorkTitle,
    type AssistantWorkItem
  } from './assistant-work';
  import { errorMessage } from './errors';
  import { invalidates, invalidationBus } from './invalidation';
  import { oneReading } from './one-reading';
  import { notifySessionFlowChange } from './session-flow';

  let { sessionId }: { sessionId: string } = $props();
  // Reading the same project again must not close a question that is open here.
  const project = $derived(sessionId);

  let items = $state<AssistantWorkItem[]>([]);
  let asking = $state('');
  let ending = $state('');
  let error = $state('');

  const load = oneReading(async () => {
    const wanted = project;
    try {
      const { items: found } = await assistantWorkApi.list(wanted);
      if (wanted === project) items = found;
    } catch {
      // The page is complete without this list; the next change asks again.
    }
  });

  async function end(item: AssistantWorkItem) {
    ending = item.id;
    error = '';
    try {
      await assistantWorkApi.end(item);
      asking = '';
      notifySessionFlowChange(sessionId);
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      ending = '';
      await load();
    }
  }

  $effect(() => {
    void project;
    items = [];
    asking = '';
    error = '';
    void load();
  });

  onMount(() =>
    invalidationBus.subscribe((change) => {
      if (
        !change.progressOnly &&
        (change.everything || invalidates(change, 'workflow', sessionId))
      )
        void load();
    })
  );
</script>

{#if items.length || error}
  <section
    class="mb-5 rounded-xl border border-[var(--line)]"
    aria-label="Unfinished work of assistants"
  >
    {#if error}<p role="alert" class="px-4 pt-3 text-sm text-[var(--danger)]">
        It could not be ended: {error}
      </p>{/if}
    <ul class="divide-y divide-[var(--line)]">
      {#each items as item (item.id)}
        <li class="flex flex-wrap items-center gap-x-4 gap-y-2 px-4 py-3">
          <Bot
            class={item.working ? 'text-[var(--accent)]' : 'muted'}
            size={18}
            aria-hidden="true"
          />
          <div class="min-w-0 flex-1 basis-64 text-sm">
            <strong class="font-semibold">{assistantWorkTitle(item)}</strong>
            <p class="muted mt-0.5">
              {#if asking === item.id}{item.completed
                  ? 'The finished parts will not be put into the project.'
                  : 'Nothing in the project changes.'}{item.working
                  ? ' The assistant loses the part it is working on.'
                  : ''}{:else}{assistantWorkState(item)}{/if}
            </p>
          </div>
          {#if asking === item.id}
            <button
              class="btn btn-secondary"
              disabled={Boolean(ending)}
              onclick={() => (asking = '')}>Keep it</button
            >
            <button
              class="btn btn-primary"
              disabled={Boolean(ending)}
              onclick={() => void end(item)}
              >{#if ending === item.id}<LoaderCircle
                  class="animate-spin"
                  size={15}
                /> Ending…{:else}End this work{/if}</button
            >
          {:else if item.can_end}
            <button
              class="btn btn-secondary"
              aria-label={`End: ${assistantWorkTitle(item)}`}
              onclick={() => (asking = item.id)}>End</button
            >
          {/if}
        </li>
      {/each}
    </ul>
  </section>
{/if}
