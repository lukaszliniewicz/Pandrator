<script lang="ts">
  import SoundPlayground from '$lib/SoundPlayground.svelte';
  import SoundLibrary from '$lib/SoundLibrary.svelte';
  import { page } from '$app/state';
  import { LibraryBig, Sparkles } from '@lucide/svelte';
  import { untrack } from 'svelte';
  import { appState } from '$lib/app-state.svelte';
  // The layout remounts this page after the selected workspace is ready.
  const workspaceId = untrack(() =>
    appState.collaborationEnabled ? appState.activeWorkspaceId : undefined
  );
  const returnTarget = $derived.by(() => {
    const target = page.url.searchParams.get('return_to');
    if (!target) return null;
    try {
      const parsed = new URL(target, 'http://local.invalid');
      return parsed.origin === 'http://local.invalid' &&
        /^\/sessions\/[a-f0-9-]{36}\/generation$/.test(parsed.pathname)
        ? parsed
        : null;
    } catch {
      return null;
    }
  });
  const returnUrl = $derived.by(() => {
    if (!returnTarget) return null;
    const query = new URLSearchParams(returnTarget.search);
    if (selectedId) query.set('sound_item', selectedId);
    return `${returnTarget.pathname}?${query}`;
  });
  let tab = $state<'playground' | 'library'>('playground');
  let selectedId = $state<string | null>(null);
  let openedFromTake = $state(false);
  let playground = $state<SoundPlayground>();
  function saved(id: string) {
    // What the person chose in the library meanwhile stays, with its edits.
    if (tab === 'library' && selectedId) return;
    selectedId = id;
    // The sound was wanted for a project: the way back to it is here.
    if (returnTarget) openSaved(id);
  }
  function openSaved(id: string) {
    selectedId = id;
    openedFromTake = true;
    tab = 'library';
  }
</script>

<header class="mb-6 flex flex-wrap items-end justify-between gap-4">
  <div>
    <h1 class="text-3xl font-semibold">Sounds & Music</h1>
    <p class="muted mt-1">
      Create, play and save effects and music for your projects.
    </p>
  </div>
  <div
    class="sounds-navigation flex gap-1 rounded-xl border border-[var(--line)] bg-[var(--paper-strong)] p-1"
    role="group"
    aria-label="Sounds and music view"
  >
    <button
      class="btn"
      class:btn-primary={tab === 'playground'}
      aria-pressed={tab === 'playground'}
      onclick={() => (tab = 'playground')}
      ><Sparkles size={16} /> Playground</button
    ><button
      class="btn"
      class:btn-primary={tab === 'library'}
      aria-pressed={tab === 'library'}
      onclick={() => {
        openedFromTake = false;
        tab = 'library';
      }}><LibraryBig size={16} /> Library</button
    >
  </div>
</header>
{#if returnUrl}<div
    class="mb-4 flex flex-wrap items-center gap-3 rounded-lg border border-[var(--line)] p-3"
  >
    <a class="btn btn-primary" href={returnUrl}
      >{selectedId ? 'Use saved sound in project' : 'Return to project'}</a
    >
    <p class="muted text-sm">
      Choose the exact variant and placement when you return.
    </p>
  </div>{/if}
<!-- Kept while the library is shown: what is written here is saved nowhere else. -->
<div hidden={tab !== 'playground'}>
  <SoundPlayground
    bind:this={playground}
    active={tab === 'playground'}
    {workspaceId}
    onsaved={saved}
    onopen={openSaved}
  />
</div>
{#if tab === 'library'}
  <SoundLibrary
    {workspaceId}
    bind:selectedId
    focusSelected={openedFromTake}
    onvariant={(id) => {
      tab = 'playground';
      void playground?.addVariant(id);
    }}
  />
{/if}
