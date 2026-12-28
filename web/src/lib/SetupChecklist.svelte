<script lang="ts">
  import { Check, X } from '@lucide/svelte';
  import { onMount } from 'svelte';
  import { modalFocus } from './modal-focus';
  import {
    readiness,
    type ReadinessKind,
    type SetupReadiness
  } from './readiness.svelte';
  import SetupWays from './SetupWays.svelte';

  let { onclose }: { onclose: () => void } = $props();
  onMount(() => readiness.watch());

  const parts: { kind: ReadinessKind; title: string; text: string }[] = [
    {
      kind: 'speech',
      title: 'Who reads',
      text: 'Needed for audiobooks and voiceovers.'
    },
    {
      kind: 'transcription',
      title: 'Who transcribes',
      text: 'Needed to start from a recording or a video.'
    },
    {
      kind: 'language_model',
      title: 'Who corrects and translates',
      text: 'A language model corrects, translates and cleans text. Pandrator reads aloud without one.'
    }
  ];
  const places = {
    this_computer: 'on this computer',
    account: 'with your account',
    server: 'on your server'
  } as const;

  function names(part: SetupReadiness[ReadinessKind]) {
    const first = part.by
      .slice(0, 3)
      .map((item) => `${item.name} ${places[item.place]}`)
      .join(', ');
    return part.by.length > 3
      ? `${first} and ${part.by.length - 3} more`
      : first;
  }
</script>

<div class="fixed inset-0 z-50 bg-black/35" role="presentation">
  <div
    use:modalFocus={{ onclose }}
    class="surface absolute inset-y-0 right-0 w-full max-w-xl overflow-y-auto p-7 sm:p-9"
    role="dialog"
    aria-modal="true"
    aria-labelledby="setup-checklist-title"
  >
    <header class="flex items-start justify-between gap-4">
      <h1 id="setup-checklist-title" class="text-3xl font-semibold">
        Set up Pandrator
      </h1>
      <button
        onclick={onclose}
        aria-label="Close setup checklist"
        class="rounded-xl border border-[var(--line)] p-2"
        ><X size={18} /></button
      >
    </header>
    {#if !readiness.value}
      <p class="muted mt-8 text-sm" role="status">
        {readiness.failed
          ? 'Pandrator could not look up what is set up.'
          : 'Looking up what is set up…'}
      </p>
      {#if readiness.failed}<button
          class="btn btn-secondary mt-4"
          onclick={() => void readiness.refresh()}>Try again</button
        >{/if}
    {:else}
      {@const setup = readiness.value}
      <div class="mt-8 space-y-9">
        {#each parts as part (part.kind)}
          {@const answer = setup[part.kind]}
          <section aria-labelledby={`setup-${part.kind}`}>
            <h2
              id={`setup-${part.kind}`}
              class="flex items-center gap-2 text-lg font-semibold"
            >
              {part.title}{#if answer.state === 'ready'}<Check
                  size={18}
                  class="text-[var(--success)]"
                  aria-hidden="true"
                /><span class="sr-only">(ready)</span>{/if}
            </h2>
            {#if answer.state === 'ready'}
              <p class="mt-1 text-sm">
                {names(answer) || 'A service you have used before.'}
              </p>
            {:else}
              <p class="muted mt-1 mb-3 text-sm">{part.text}</p>
              {#if answer.state === 'unknown'}
                <p class="text-sm" role="status">
                  Pandrator Manager has not answered yet…
                </p>
              {:else if setup.can_manage}
                <SetupWays kind={part.kind} />
              {:else}
                <p class="text-sm">
                  A Manager of this workspace or an Administrator can set this
                  up.
                </p>
              {/if}
            {/if}
          </section>
        {/each}
      </div>
      <p class="mt-9 text-sm">
        <a class="font-semibold text-[var(--accent)]" href="/providers"
          >All providers and services</a
        >
      </p>
    {/if}
  </div>
</div>
