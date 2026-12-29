<script lang="ts">
  import { Ban, Bot, Check, CircleAlert, LoaderCircle } from '@lucide/svelte';
  import type { MediaEditDispatchRun } from './api-models';

  let {
    run,
    cancelling = false,
    oncancel
  }: {
    run: MediaEditDispatchRun;
    cancelling?: boolean;
    oncancel: () => void;
  } = $props();

  const words: Record<string, [title: string, detail: string]> = {
    ready: [
      'Waiting for your assistant',
      'Ask the assistant that you connected to Pandrator to take the waiting edit of this project. You can leave this page meanwhile.'
    ],
    running: [
      'Your assistant is reading the recording',
      'If you change the cuts in the meantime, its proposal will not be used.'
    ],
    finalizing: [
      'Adding the proposal',
      'The proposed cuts are being fitted to the pauses in the recording.'
    ],
    completed: [
      'The proposal is in the list of cuts',
      'Look through every red range before you render.'
    ],
    cancelled: ['The task was cancelled', 'Your cuts are as they were.'],
    superseded: [
      'The task has ended',
      'The cuts or the instructions were changed after it was created. Create a new one if you still want a proposal.'
    ]
  };
  const text = $derived(
    words[run.status] ?? [
      'The task failed',
      run.error_message || 'No cuts were changed.'
    ]
  );
</script>

<section
  class="surface flex min-w-0 flex-wrap items-start gap-3 rounded-2xl p-4"
  aria-live="polite"
>
  <span class="mt-0.5 shrink-0 text-[var(--accent)]">
    {#if run.status === 'ready'}<Bot size={19} />
    {:else if run.status === 'running' || run.status === 'finalizing'}<LoaderCircle
        class="animate-spin"
        size={19}
      />
    {:else if run.status === 'completed'}<Check
        class="text-[var(--success)]"
        size={19}
      />
    {:else if run.status === 'cancelled' || run.status === 'superseded'}<Ban
        class="muted"
        size={19}
      />
    {:else}<CircleAlert class="text-[var(--danger)]" size={19} />{/if}
  </span>
  <div class="min-w-0 flex-1 basis-60">
    <strong class="text-sm">{text[0]}</strong>
    <p class="muted mt-1 text-sm leading-relaxed">{text[1]}</p>
  </div>
  {#if run.status === 'ready' || run.status === 'running'}<button
      class="btn btn-secondary"
      disabled={cancelling}
      onclick={oncancel}>{cancelling ? 'Cancelling…' : 'Cancel task'}</button
    >{/if}
</section>
