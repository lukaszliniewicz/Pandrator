<script lang="ts">
  import { goto } from '$app/navigation';
  import { page } from '$app/state';
  import {
    AudioLines,
    BookOpenText,
    Captions,
    ChevronRight,
    CirclePlus,
    Scissors
  } from '@lucide/svelte';
  import { remember, remembered } from '$lib/browser-storage';
  import { appState } from '$lib/app-state.svelte';
  import { settingApi } from '$lib/admin-api';
  import { WORKFLOW_LABELS } from '$lib/library-display';
  import { projectActivity } from '$lib/project-library';
  import { managerOperationStore } from '$lib/manager-operation-store.svelte';
  import { readiness } from '$lib/readiness.svelte';
  import NewSessionWizard from '$lib/NewSessionWizard.svelte';
  import SetupChecklist from '$lib/SetupChecklist.svelte';
  import SetupWays from '$lib/SetupWays.svelte';
  import BackgroundWorkStatus from '$lib/BackgroundWorkStatus.svelte';
  import { onMount, untrack } from 'svelte';
  let wizard = $state(false);
  let initialKind = $state<
    'audiobook' | 'subtitles' | 'voiceover' | 'media_edit'
  >('audiobook');
  let skipKindStep = $state(false);
  type WebPreferences = {
    show_startup_wizard?: boolean;
    retention_days?: number;
  };
  function start(kind: typeof initialKind) {
    initialKind = kind;
    skipKindStep = true;
    wizard = true;
  }
  const setupOpen = $derived(page.url.searchParams.get('setup') === '1');
  const speechMissing = $derived(readiness.value?.speech.state === 'missing');
  const transcriptionMissing = $derived(
    readiness.value?.transcription.state === 'missing' &&
      appState.sessions.some((item) => item.workflow_kind !== 'audiobook')
  );
  // Nothing has been loaded, and nothing is being loaded either.
  const projectsFailed = $derived(
    !appState.snapshotLoading &&
      ['idle', 'failed'].includes(appState.sessionsState)
  );
  onMount(() => readiness.watch());
  const installed = $derived(
    managerOperationStore.operation?.state === 'succeeded'
      ? managerOperationStore.operation.id
      : ''
  );
  $effect(() => {
    if (installed) untrack(() => void readiness.refresh());
  });
  onMount(async () => {
    if (!appState.isAdministrator) return;
    if (remembered('pandrator-guided-creation-shown', 'sessionStorage')) return;
    try {
      const setting = await settingApi.get<WebPreferences>('web.preferences');
      if (setting.value?.show_startup_wizard) {
        wizard = true;
        remember('pandrator-guided-creation-shown', '1', 'sessionStorage');
      }
    } catch {
      /* Startup guidance is optional when preferences are unavailable. */
    }
  });
</script>

<div class="mx-auto max-w-7xl">
  <header class="flex flex-wrap items-end justify-between gap-6">
    <div>
      <h1 class="mt-2 text-4xl font-semibold tracking-[-.04em]">
        Create a project
      </h1>
      <p class="muted mt-3 max-w-2xl">
        Choose what you want to make, or go on with one of your projects below.
      </p>
    </div>
    <button
      onclick={() => {
        initialKind = 'audiobook';
        skipKindStep = false;
        wizard = true;
      }}
      class="flex items-center gap-2 rounded-xl bg-[var(--action-bg)] px-4 py-3 text-sm font-semibold text-white"
      ><CirclePlus size={18} /> New project</button
    >
  </header>
  {#if speechMissing}<section
      class="surface mt-8 rounded-2xl p-6"
      aria-labelledby="who-reads"
    >
      <h2 id="who-reads" class="text-xl font-semibold">Choose who will read</h2>
      {#if readiness.value?.can_manage}
        <p class="muted mt-1 mb-4 max-w-2xl text-sm">
          Pandrator has no voice yet. One of these is enough, and you can add
          others later.
        </p>
        <SetupWays kind="speech" />
      {:else}
        <p class="muted mt-1 max-w-2xl text-sm">
          Pandrator has no voice yet. A Manager of this workspace or an
          Administrator can add one under Providers &amp; services.
        </p>
      {/if}
    </section>{/if}
  <section class="mt-9 grid gap-4 md:grid-cols-2 xl:grid-cols-4">
    <button onclick={() => start('audiobook')} class="task"
      ><BookOpenText size={26} />
      <h2>Generate an audiobook</h2>
      <p>Clean, prepare, narrate, review, and export long-form text.</p></button
    ><button onclick={() => start('subtitles')} class="task"
      ><Captions size={26} />
      <h2>Create subtitles</h2>
      <p>Transcribe media or refine and translate an existing SRT.</p></button
    ><button onclick={() => start('voiceover')} class="task"
      ><AudioLines size={26} />
      <h2>Create a voiceover</h2>
      <p>
        Build dubbed audio directly from subtitles or start with media.
      </p></button
    ><button onclick={() => start('media_edit')} class="task"
      ><Scissors size={26} />
      <h2>Edit a recording</h2>
      <p>
        Plan precise cuts from Zoom captions or a fresh ASR transcript, then
        render synchronized video and subtitles.
      </p></button
    >
  </section>
  <div
    class="surface mt-5 flex flex-wrap items-center gap-x-4 rounded-xl hover:bg-[var(--accent-soft)]"
  >
    <a
      href="/transcribe"
      class="flex min-w-0 flex-1 basis-60 items-center gap-4 p-5"
    >
      <AudioLines size={24} class="shrink-0" />
      <!-- Known a moment after the page: the same lines, so nothing moves. -->
      <span
        ><strong class="block">Quick Transcribe</strong><span
          class="muted text-sm"
          >{transcriptionMissing && !speechMissing
            ? 'Nothing here can transcribe yet. Projects from a recording or a video need it too.'
            : 'Upload or record audio. Get text or subtitles without creating a project.'}</span
        ></span
      >
      <ChevronRight size={18} class="ml-auto shrink-0" />
    </a>
    {#if transcriptionMissing && !speechMissing}<a
        class="px-5 pb-5 text-sm font-semibold text-[var(--accent)] sm:pb-0"
        href="/?setup=1">Choose who transcribes</a
      >{/if}
  </div>
  <div class="mt-10">
    <BackgroundWorkStatus jobs={appState.jobs} brief />
    <section>
      <div class="mb-3 flex items-center justify-between">
        <h2 class="section-label">Recent projects</h2>
        <a
          href="/sessions"
          class="muted flex items-center gap-1 text-xs font-semibold"
          >View all <ChevronRight size={14} /></a
        >
      </div>
      <div class="surface overflow-hidden rounded-2xl">
        {#if appState.snapshotLoading && !appState.sessions.length}<div
            class="grid min-h-28 place-items-center"
          >
            <span class="section-label">Loading recent projects…</span>
          </div>{:else if projectsFailed}<div class="p-9 text-center text-sm">
            <p role="alert">
              Your projects could not be loaded. {appState.error}
            </p>
            <button
              class="btn btn-secondary mt-4"
              onclick={() => void appState.retryWorkspaceLoad()}
              >Try again</button
            >
          </div>{:else}{#each appState.sessions.slice(0, 6) as session}<a
              href={`/sessions/${session.id}`}
              class="flex items-center gap-4 border-b border-[var(--line)] p-4 last:border-0 hover:bg-[var(--accent-soft)]"
              ><div
                class="grid size-10 place-items-center rounded-xl bg-[var(--accent-soft)] text-[var(--accent)]"
              >
                {#if session.workflow_kind === 'audiobook'}<BookOpenText
                    size={18}
                  />{:else if session.workflow_kind === 'voiceover'}<AudioLines
                    size={18}
                  />{:else if session.workflow_kind === 'media_edit'}<Scissors
                    size={18}
                  />{:else}<Captions size={18} />{/if}
              </div>
              <div class="min-w-0 flex-1">
                <div class="truncate font-semibold">{session.name}</div>
                <div class="muted mt-1 text-xs">
                  {WORKFLOW_LABELS[session.workflow_kind]} · {projectActivity(
                    session,
                    appState.jobs
                  )}
                </div>
              </div>
              <ChevronRight size={17} /></a
            >{:else}<div class="muted p-9 text-center text-sm">
              No projects yet. Choose above what you want to make.
            </div>{/each}{/if}
      </div>
    </section>
  </div>
</div>
{#if wizard}<NewSessionWizard
    {initialKind}
    startAtSource={skipKindStep}
    onclose={() => (wizard = false)}
  />{/if}
{#if setupOpen}<SetupChecklist onclose={() => void goto('/')} />{/if}

<style>
  .task {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    min-height: 12rem;
    border: 1px solid var(--line);
    border-radius: 1rem;
    background: var(--paper-strong);
    padding: 1.5rem;
    text-align: left;
  }
  .task :global(svg) {
    color: var(--accent);
  }
  .task h2 {
    margin-top: 1.3rem;
    font-size: 1.15rem;
    font-weight: 700;
  }
  .task p {
    margin-top: 0.5rem;
    color: var(--muted);
    font-size: 0.85rem;
    line-height: 1.55;
  }
  .task:hover {
    border-color: var(--accent);
  }
</style>
