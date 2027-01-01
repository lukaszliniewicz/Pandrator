<script lang="ts">
  import { onMount } from 'svelte';
  import { ApiError } from './api';
  import { errorMessage } from './errors';
  import SoundPreview from './SoundPreview.svelte';
  import SoundDownload from './SoundDownload.svelte';
  import {
    soundDetail,
    soundTags,
    updateSound,
    type SoundDetail,
    type SoundItem
  } from './sound-api';
  let {
    itemId,
    focused = false,
    onclose,
    onchange,
    onvariant,
    workspaceId
  }: {
    itemId: string;
    /** Opened by choosing it: below the list it would otherwise go unnoticed. */
    focused?: boolean;
    onclose: () => void;
    onchange: () => void;
    onvariant?: (itemId: string) => void;
    workspaceId?: string;
  } = $props();
  let detail = $state<SoundDetail | null>(null);
  let name = $state('');
  let tags = $state('');
  let error = $state('');
  let busy = $state(false);
  let heading: HTMLHeadingElement;
  let alive = true;
  let requestId = 0;
  const written = () =>
    Boolean(
      detail && (name !== detail.name || tags !== detail.tags.join(', '))
    );
  /**
   * `changed`: here, just now. `saved`: the name and tags that were sent. Any
   * others that were typed stay.
   */
  async function load(
    cursor?: string,
    { changed = false, saved }: { changed?: boolean; saved?: string[] } = {}
  ) {
    const request = ++requestId;
    try {
      const result = await soundDetail(itemId, cursor, workspaceId);
      if (!alive || request !== requestId) return;
      const keep =
        written() && !(saved && name === saved[0] && tags === saved[1]);
      // With the older revision, saving over somebody else's name is refused.
      detail =
        keep && detail && !changed
          ? { ...detail, variants: result.variants }
          : result;
      if (keep) return;
      name = result.name;
      tags = result.tags.join(', ');
    } catch (caught) {
      if (alive && request === requestId) error = errorMessage(caught);
    }
  }
  async function change(changes: Parameters<typeof updateSound>[1]) {
    if (!detail || busy) return;
    const saved = changes.name === undefined ? undefined : [name, tags];
    busy = true;
    error = '';
    try {
      await updateSound(detail as SoundItem, changes, workspaceId);
      await load(undefined, { changed: true, saved });
      if (alive) onchange();
    } catch (caught) {
      if (!alive) return;
      error = errorMessage(caught);
      if (caught instanceof ApiError && caught.status === 409) {
        await load(undefined, { changed: true });
        error =
          'This clip was changed elsewhere in the meantime. What you typed is kept. Try again.';
      }
    } finally {
      if (alive) busy = false;
    }
  }
  onMount(() => {
    alive = true;
    if (focused) heading.focus();
    void load();
    return () => {
      alive = false;
      requestId++;
    };
  });
</script>

<section class="surface rounded-2xl p-5" aria-label="Sound or music details">
  <header class="mb-4 flex items-center justify-between gap-3">
    <h2 class="text-lg font-semibold" tabindex="-1" bind:this={heading}>
      {detail?.name ?? 'Loading clip…'}
    </h2>
    <button
      class="btn btn-secondary"
      onclick={onclose}
      aria-label="Close sound details">Close</button
    >
  </header>
  {#if error}<p role="alert" class="mb-3 text-[var(--danger)]">{error}</p>{/if}
  {#if detail}
    <form
      class="space-y-3"
      onsubmit={(event) => {
        event.preventDefault();
        void change({ name, tags: soundTags(tags) });
      }}
    >
      <label class="block text-sm"
        >Name<input
          class="input block w-full mt-1"
          bind:value={name}
          required
          maxlength="255"
        /></label
      >
      <label class="block text-sm"
        >Tags <span class="muted">(comma separated)</span><input
          class="input block w-full mt-1"
          bind:value={tags}
        /></label
      >
      <div class="flex flex-wrap gap-2">
        <button class="btn btn-primary" disabled={busy}>Save</button>
        <button
          type="button"
          class="btn btn-secondary"
          disabled={busy}
          onclick={() => change({ archived: !detail?.archived })}
          >{detail.archived ? 'Restore to library' : 'Archive'}</button
        >
        {#if onvariant}<button
            type="button"
            class="btn btn-secondary"
            disabled={busy}
            onclick={() => onvariant?.(itemId)}>Add a variant</button
          >{/if}
      </div>
    </form>
    <p class="muted my-4 text-sm">
      Variants keep their original audio. Archiving keeps clips already used in
      projects available.
    </p>
    <h3 class="mb-2 font-semibold">Variants</h3>
    <ul class="space-y-3">
      {#each detail.variants.items as variant (variant.id)}
        <li class="rounded-lg border border-[var(--line)] p-3">
          <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
            <span class="text-sm"
              >{variant.provenance.kind === 'music'
                ? 'Music · '
                : ''}{variant.duration_seconds?.toFixed(2)}s · {variant
                .provenance.operation === 'import'
                ? 'Imported'
                : variant.provenance.model_id}
              {#if variant.id === detail.preferred_variant?.id}<span
                  class="ml-2 text-[var(--accent)]">Preferred</span
                >{/if}
            </span>
            <div class="flex flex-wrap gap-2">
              <SoundDownload
                candidate={variant}
                label={`${detail.name} variant`}
              />
              {#if variant.id !== detail.preferred_variant?.id}<button
                  class="btn btn-secondary"
                  disabled={busy}
                  onclick={() => change({ preferred_variant_id: variant.id })}
                  >Use by default</button
                >{/if}
            </div>
          </div>
          <SoundPreview candidate={variant} label={`${detail.name} variant`} />
          {#if variant.provenance.prompt}<p class="muted mt-2 text-sm">
              {variant.provenance.prompt}
            </p>{/if}
          {#if variant.provenance.lyrics || variant.provenance.parameters}
            <details class="mt-3 text-sm">
              <summary class="cursor-pointer text-[var(--accent)]"
                >Generation settings</summary
              >
              {#if variant.provenance.lyrics}<p
                  class="muted mt-2 whitespace-pre-wrap"
                >
                  {variant.provenance.lyrics}
                </p>{/if}
              {#if variant.provenance.parameters && Object.keys(variant.provenance.parameters).length}
                <dl class="muted mt-2 grid grid-cols-2 gap-x-3 gap-y-1 text-xs">
                  {#each Object.entries(variant.provenance.parameters) as [key, value] (key)}
                    <dt>{key.replaceAll('_', ' ')}</dt>
                    <dd>{String(value)}</dd>
                  {/each}
                </dl>
              {/if}
            </details>
          {/if}
        </li>
      {/each}
    </ul>
    <div class="mt-3 flex gap-2">
      <button class="btn btn-secondary" onclick={() => load()} disabled={busy}
        >Latest variants</button
      >
      {#if detail.variants.next_cursor}<button
          class="btn btn-secondary"
          onclick={() => load(detail?.variants.next_cursor ?? undefined)}
          disabled={busy}>Next variants</button
        >{/if}
    </div>
  {/if}
</section>
