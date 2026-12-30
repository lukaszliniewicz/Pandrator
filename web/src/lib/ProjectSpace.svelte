<script lang="ts">
  import { untrack } from 'svelte';
  import type { ApiSchema } from './api';
  import { formatBytes } from './artifact-display';
  import { sessionApi } from './domain-api';
  import { errorMessage } from './errors';

  type Space = ApiSchema<'ProjectSpace'>;
  type Group = Space['groups'][number];
  let {
    sessionId,
    onchange
  }: { sessionId: string; onchange?: (bytes: number) => void } = $props();

  const LABELS: Record<Group['kind'], string> = {
    working: 'Mixed soundtracks and previews',
    joined: 'Joined narration',
    exports: 'Finished exports',
    edits: 'Edited recordings',
    recordings: 'Recorded passages',
    sources: 'Sources',
    other: 'Texts and other files'
  };
  const AGAIN: Partial<Record<Group['kind'], string>> = {
    working: 'Pandrator makes them again when it needs them.',
    joined: 'The next export joins the recordings again.'
  };
  let space = $state<Space | null>(null);
  let clearing = $state<Group['kind'] | ''>('');
  let error = $state('');
  let done = $state('');

  async function load() {
    error = '';
    try {
      space = await sessionApi.space(sessionId);
    } catch (caught) {
      error = errorMessage(caught);
    }
  }
  async function clear(group: Group) {
    if (group.kind !== 'working' && group.kind !== 'joined') return;
    if (
      group.kind === 'joined' &&
      !window.confirm(
        `Remove the joined narration of this project (${formatBytes(group.bytes)})? Finished exports and all recordings stay. The next export joins the recordings again, which takes some minutes for a long book.`
      )
    )
      return;
    clearing = group.kind;
    error = done = '';
    try {
      const cleared = await sessionApi.clearSpace(sessionId, group.kind);
      space = cleared.space;
      done = `${formatBytes(cleared.freed_bytes)} are free again.`;
      if (cleared.kept)
        done += ` ${cleared.kept} ${cleared.kept === 1 ? 'file stays' : 'files stay'}: ${cleared.reason ?? ''}`;
      onchange?.(cleared.space.bytes);
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      clearing = '';
    }
  }
  $effect(() => {
    void sessionId;
    untrack(() => void load());
  });
</script>

{#if space?.groups.length}
  <h3 class="text-sm font-semibold">Disk space: {formatBytes(space.bytes)}</h3>
  <ul class="mt-2 divide-y divide-[var(--line)] text-sm">
    {#each space.groups as group (group.kind)}
      <li class="flex flex-wrap items-center gap-x-4 gap-y-1 py-2">
        <div class="min-w-48 flex-1">
          {LABELS[group.kind]}
          {#if AGAIN[group.kind]}<span class="muted block text-xs"
              >{AGAIN[group.kind]}</span
            >{/if}
        </div>
        <span class="muted tabular-nums"
          >{formatBytes(group.bytes)} in {group.files.toLocaleString()}
          {group.files === 1 ? 'file' : 'files'}</span
        >
        {#if group.can_be_made_again}<button
            type="button"
            class="btn btn-secondary"
            aria-label={`Clear: ${LABELS[group.kind].toLowerCase()}`}
            disabled={Boolean(clearing)}
            onclick={() => clear(group)}
            >{clearing === group.kind ? 'Clearing…' : 'Clear'}</button
          >{:else if group.kind === 'exports'}<a
            class="underline"
            href={`/sessions/${sessionId}/output`}>Choose what to remove</a
          >{/if}
      </li>
    {/each}
  </ul>
{/if}
{#if done}<p class="mt-2 text-sm" role="status">{done}</p>{/if}
{#if error}<p class="mt-2 text-sm text-[var(--danger)]" role="alert">
    {error}
  </p>{/if}
