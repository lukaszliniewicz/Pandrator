<script lang="ts">
  import { ChevronRight } from '@lucide/svelte';
  import { ApiError } from './api';
  import { sessionApi } from './domain-api';
  import { errorMessage } from './errors';
  import {
    REASON_TITLES,
    restoredMessage,
    type LeftOutPage,
    type LeftOutPassage
  } from './left-out';

  let {
    sessionId,
    artifactId,
    onchanged = () => {}
  }: {
    sessionId: string;
    /** The cleaned text whose left-out passages are shown. */
    artifactId: string;
    onchanged?: (artifactId: string) => void;
  } = $props();

  const PAGE = 50;
  type Group = { entries: LeftOutPassage[]; more: boolean; loading: boolean };

  let overview = $state<LeftOutPage | null>(null);
  let groups = $state<Record<string, Group>>({});
  let error = $state('');
  let message = $state('');
  let busy = $state(false);
  // The text shown now: putting a passage back makes a new one.
  let shown = $state('');
  let loadId = 0;

  $effect(() => {
    if (artifactId && artifactId !== shown) void load(artifactId);
  });

  async function load(id: string) {
    const run = ++loadId;
    shown = id;
    error = '';
    try {
      const page = await sessionApi.leftOut(sessionId, id, { limit: 1 });
      if (run !== loadId) return;
      overview = page;
      const open = Object.keys(groups);
      groups = {};
      await Promise.all(open.map((reason) => loadGroup(reason)));
    } catch (caught) {
      if (run !== loadId) return;
      overview = null;
      // Texts cleaned by an earlier version have no list.
      if (!(caught instanceof ApiError && caught.status === 404))
        error = errorMessage(caught);
    }
  }

  async function loadGroup(reason: string) {
    const run = loadId;
    const known = groups[reason]?.entries ?? [];
    groups[reason] = { entries: known, more: false, loading: true };
    try {
      const page = await sessionApi.leftOut(sessionId, shown, {
        reason,
        offset: known.length,
        limit: PAGE
      });
      if (run !== loadId) return;
      groups[reason] = {
        entries: [...known, ...page.entries],
        more: page.has_more,
        loading: false
      };
    } catch (caught) {
      if (run !== loadId) return;
      delete groups[reason];
      error = errorMessage(caught);
    }
  }

  async function change(body: {
    entry_ids?: string[];
    reason?: string;
    take_back?: boolean;
  }) {
    if (!overview || busy) return;
    busy = true;
    error = '';
    message = '';
    try {
      const result = await sessionApi.restoreLeftOut(sessionId, shown, {
        ...body,
        expected_clean_text_artifact_id: overview.clean_text_artifact_id,
        expected_content_hash: overview.expected_content_hash
      });
      message = body.take_back
        ? 'The next cleaning will leave this passage out again.'
        : restoredMessage(result);
      const next = result.clean_text_artifact_id;
      await load(next);
      if (next !== artifactId) onchanged(next);
    } catch (caught) {
      error = errorMessage(caught);
      if (caught instanceof ApiError && caught.status === 409) {
        const reason = error;
        await load(shown);
        error = reason;
      }
    } finally {
      busy = false;
    }
  }
</script>

{#if error}<p role="alert" class="text-sm text-[var(--danger)]">{error}</p>{/if}
<p role="status" class="mb-3 text-sm" class:sr-only={!message}>{message}</p>
{#if overview}
  {#if overview.total || overview.kept.length}
    <div class="divide-y divide-[var(--line)] border-y border-[var(--line)]">
      {#each overview.groups as group (group.reason)}
        {@const opened = groups[group.reason]}
        <details
          ontoggle={(event) => {
            if (event.currentTarget.open && !groups[group.reason])
              void loadGroup(group.reason);
          }}
        >
          <summary class="flex cursor-pointer items-center gap-2 py-3"
            ><ChevronRight size={16} class="arrow" aria-hidden="true" /><span
              class="font-semibold"
              >{REASON_TITLES[group.reason] ?? group.label}</span
            ><span class="muted text-sm">{group.count}</span></summary
          >
          <ul class="space-y-4 pb-4" aria-busy={opened?.loading}>
            {#each opened?.entries ?? [] as passage (passage.id)}
              <li class="flex flex-wrap items-start justify-between gap-3">
                <div class="min-w-0 flex-1 basis-72">
                  {#if passage.text.length > 240}<details class="passage">
                      <summary class="cursor-pointer text-sm"
                        >{passage.first_words}</summary
                      >
                      <p class="mt-2 whitespace-pre-line text-sm">
                        {passage.text}
                      </p>
                    </details>{:else}<p class="whitespace-pre-line text-sm">
                      {passage.text}
                    </p>{/if}
                  <p class="muted mt-1 text-sm">
                    {passage.place}{passage.count > 1
                      ? `, ${passage.count} times`
                      : ''}{passage.part ? '; words inside a passage' : ''}
                  </p>
                </div>
                {#if !passage.part}<button
                    type="button"
                    class="btn btn-sm btn-secondary"
                    disabled={busy}
                    onclick={() => change({ entry_ids: [passage.id] })}
                    >Read it after all</button
                  >{/if}
              </li>
            {/each}
          </ul>
          {#if opened?.loading}<p class="muted pb-4 text-sm">Loading…</p>{/if}
          <div class="flex flex-wrap gap-2 pb-4">
            {#if opened?.more}<button
                type="button"
                class="btn btn-sm btn-secondary"
                disabled={busy || opened.loading}
                onclick={() => loadGroup(group.reason)}>Show more</button
              >{/if}
            {#if group.count > 1 && opened?.entries.some((item) => !item.part)}<button
                type="button"
                class="btn btn-sm btn-secondary"
                disabled={busy}
                onclick={() => change({ reason: group.reason })}
                >Read all of these after all</button
              >{/if}
          </div>
        </details>
      {/each}
      {#if overview.kept.length}
        <details>
          <summary class="flex cursor-pointer items-center gap-2 py-3"
            ><ChevronRight size={16} class="arrow" aria-hidden="true" /><span
              class="font-semibold">Put back by you</span
            ><span class="muted text-sm">{overview.kept.length}</span></summary
          >
          <ul class="space-y-4 pb-4">
            {#each overview.kept as choice (choice.key)}
              <li class="flex flex-wrap items-start justify-between gap-3">
                <div class="min-w-0 flex-1 basis-72">
                  <p class="text-sm">{choice.first_words}</p>
                  <p class="muted mt-1 text-sm">{choice.place}</p>
                </div>
                <button
                  type="button"
                  class="btn btn-sm btn-secondary"
                  disabled={busy}
                  onclick={() =>
                    change({ entry_ids: [choice.key], take_back: true })}
                  >Leave out next time</button
                >
              </li>
            {/each}
          </ul>
        </details>
      {/if}
    </div>
  {:else}
    <p class="muted text-sm">Nothing was left out. The whole text is read.</p>
  {/if}
{/if}

<style>
  details :global(.arrow) {
    flex: none;
    transition: transform 0.15s;
  }
  details[open] > summary :global(.arrow) {
    transform: rotate(90deg);
  }
  @media (prefers-reduced-motion: reduce) {
    details :global(.arrow) {
      transition: none;
    }
  }
</style>
