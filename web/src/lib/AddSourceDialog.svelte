<script lang="ts">
  import { errorMessage } from './errors';
  import {
    BookOpenText,
    FileText,
    Link2,
    LoaderCircle,
    Upload,
    X
  } from '@lucide/svelte';
  import { uploadFailure, uploadManagedFile, uploadsInParts } from './api';
  import { sessionApi, sourceApi } from './domain-api';
  import type { SourceAsset } from './api-models';
  import SearchReplaceBar from './SearchReplaceBar.svelte';
  import { editMatch, showMatch } from './search-highlight';
  import { modalFocus } from './modal-focus';
  import { untrack } from 'svelte';
  import { appState } from './app-state.svelte';
  import { useSessionContext } from './session-context';
  import { ACCEPT_VIDEO, isAudioName, isVideoName } from './source-types';
  import {
    libraryFilename,
    pastedExtension,
    pastedFile,
    sourceMisfit
  } from './source-fit';

  const radioGroupId = $props.id();
  let {
    sessionId,
    allowTranscriptRole = false,
    sourceRole = 'primary',
    onpick,
    onclose,
    onadded
  }: {
    sessionId: string;
    allowTranscriptRole?: boolean;
    sourceRole?: 'primary' | 'media';
    onpick?: (sourceId: string) => Promise<unknown>;
    onclose: () => void;
    onadded: (message: string) => void | Promise<void>;
  } = $props();
  const sessionContext = useSessionContext();
  const workspaceId = untrack(() =>
    appState.collaborationEnabled && !appState.projectLink
      ? ((sessionContext?.session?.id === sessionId
          ? sessionContext.session.workspace_id
          : appState.sessions.find((item) => item.id === sessionId)
              ?.workspace_id) ?? appState.activeWorkspaceId)
      : undefined
  );

  type SourceMode = 'upload' | 'paste' | 'url' | 'reuse';
  let mode = $state<SourceMode>('upload');
  let role = $state<'primary' | 'transcript' | 'media'>('primary');
  $effect(() => {
    if (sourceRole === 'media') role = 'media';
  });
  // A list, as the field wants it: a field that comes back shows its file.
  let files = $state<FileList | null>(null);
  const file = $derived(files?.[0] ?? null);
  let pastedText = $state('');
  let pastedName = $state('Pasted text');
  let sourceUrl = $state('');
  let sourceAssetId = $state('');
  let sources = $state<SourceAsset[]>([]);
  let sourcesBusy = $state(false);
  let sourcesError = $state('');
  let sourcesRequested = false;
  let busy = $state(false);
  let progress = $state(0);
  let progressDetail = $state('');
  let error = $state('');
  let pastedTextArea = $state<HTMLTextAreaElement>();
  let previousRole: typeof role = 'primary';

  function isRoleCompatible(source: SourceAsset) {
    const names = [source.display_name ?? '', source.kind ?? ''];
    const name = names.join('.').toLowerCase();
    const mime = String(source.mime_type ?? '').toLowerCase();
    if (role === 'media')
      return (
        /^(audio|video)\//.test(mime) ||
        names.some((part) => isVideoName(part) || isAudioName(part))
      );
    return role === 'transcript'
      ? /\.(srt|vtt|txt)(?:\.|$)/.test(name) ||
          ['text/plain', 'text/vtt', 'application/x-subrip'].includes(mime)
      : mime.startsWith('video/') || names.some(isVideoName);
  }

  const compatibleSources = $derived(
    allowTranscriptRole || role === 'media'
      ? sources.filter(isRoleCompatible)
      : sources
  );

  $effect(() => {
    if (
      (allowTranscriptRole || role === 'media') &&
      !compatibleSources.some((source) => source.id === sourceAssetId)
    )
      sourceAssetId = compatibleSources[0]?.id ?? '';
  });

  $effect(() => {
    const nextRole = role;
    if (!allowTranscriptRole || nextRole === previousRole) return;
    files = new DataTransfer().files;
    if (
      (nextRole === 'primary' && mode === 'paste') ||
      (nextRole === 'transcript' && mode === 'url')
    )
      mode = 'upload';
    previousRole = nextRole;
  });

  const choices = [
    {
      id: 'upload',
      label: 'Upload',
      description: 'Choose a file from this device.',
      icon: Upload
    },
    {
      id: 'paste',
      label: 'Paste text',
      description: 'Create a reusable text source.',
      icon: FileText
    },
    {
      id: 'url',
      label: 'Public URL',
      description: 'Download supported audio or video.',
      icon: Link2
    },
    {
      id: 'reuse',
      label: 'Source library',
      description: 'Attach an existing managed source.',
      icon: BookOpenText
    }
  ] as const;

  async function loadSources() {
    sourcesRequested = true;
    sourcesBusy = true;
    sourcesError = '';
    try {
      sources = (await sourceApi.list(false, true, workspaceId)).items;
      sourceAssetId ||= sources[0]?.id ?? '';
    } catch (caught) {
      sources = [];
      sourceAssetId = '';
      sourcesError = errorMessage(caught);
    } finally {
      sourcesBusy = false;
    }
  }

  const kind = untrack(
    () =>
      (sessionContext?.session?.id === sessionId
        ? sessionContext.session
        : appState.sessions.find((item) => item.id === sessionId)
      )?.workflow_kind
  );
  const chosenFilename = $derived.by(() => {
    if (mode === 'upload') return file?.name ?? '';
    if (mode === 'paste')
      return pastedText.trim() ? `pasted${pastedExtension(pastedText)}` : '';
    const source = compatibleSources.find((item) => item.id === sourceAssetId);
    return mode === 'reuse' && source ? libraryFilename(source) : '';
  });
  // A project with a workflow of its own may have a step for any file.
  const misfit = $derived(
    kind &&
      role === 'primary' &&
      sessionContext?.outcome?.value?.focus !== 'custom'
      ? sourceMisfit(kind, chosenFilename)
      : null
  );
  let closeRefused = $state(false);
  // Set while the file is being sent; what the server does with it is not stopped.
  let sending = $state<AbortController>();
  // Closing would not stop the upload, and the project would change later on.
  function close() {
    if (busy) closeRefused = true;
    else onclose();
  }

  function valid() {
    if (misfit) return false;
    if (mode === 'upload') return Boolean(file);
    if (mode === 'paste')
      return Boolean(pastedText.trim() && pastedName.trim());
    if (mode === 'url') return Boolean(sourceUrl.trim());
    return Boolean(
      sourceAssetId &&
      (!(allowTranscriptRole || role === 'media') ||
        compatibleSources.some((source) => source.id === sourceAssetId))
    );
  }

  async function attachSource(sourceId: string) {
    if (onpick) return onpick(sourceId);
    const session = await sessionApi.get(sessionId);
    return sessionApi.attachSource(sessionId, sourceId, session.revision, role);
  }

  async function add() {
    if (!valid()) return;
    busy = true;
    closeRefused = false;
    progress = 0;
    progressDetail =
      mode === 'paste' ? 'Creating pasted source' : 'Uploading source';
    error = '';
    try {
      let message =
        role === 'transcript'
          ? 'Captions attached as the current editorial transcript.'
          : 'Source added and selected as the current input.';
      if (mode === 'upload' && file) {
        const projectStaging = Boolean(
          appState.projectLink && (onpick || role !== 'primary')
        );
        const stop = new AbortController();
        const inParts = uploadsInParts(file);
        if (inParts) sending = stop;
        const uploaded = await uploadManagedFile(
          file,
          (role === 'primary' && !onpick) || appState.projectLink
            ? sessionId
            : undefined,
          (value) => {
            progress = value;
            // It starts to send again when the server has lost a part.
            sending = inParts && value < 1 ? stop : undefined;
            progressDetail =
              value < 1 ? 'Uploading source' : 'Finishing the source';
          },
          workspaceId,
          { attachToSession: !projectStaging, signal: stop.signal }
        );
        if (role !== 'primary' || onpick) {
          const sourceId = String(uploaded.source_asset_id ?? '');
          if (!sourceId)
            throw new Error('The upload did not create a reusable source.');
          await attachSource(sourceId);
        }
      } else if (mode === 'paste') {
        const safeName =
          pastedName
            .trim()
            .replace(/[\\/:*?"<>|]+/g, '-')
            .replace(/\.(?:txt|srt|vtt)$/i, '') || 'Pasted text';
        const uploaded = await uploadManagedFile(
          pastedFile(pastedText, safeName),
          role === 'primary' && !onpick ? sessionId : undefined,
          (value) => (progress = value),
          workspaceId
        );
        if (role !== 'primary' || onpick) {
          const sourceId = String(uploaded.source_asset_id ?? '');
          if (!sourceId)
            throw new Error('The upload did not create a reusable source.');
          await attachSource(sourceId);
        }
      } else if (mode === 'url') {
        await sessionApi.downloadSourceUrl(sessionId, sourceUrl.trim());
        message =
          'Source download queued. It will become the current input when the download finishes.';
      } else {
        await attachSource(sourceAssetId);
        message =
          role === 'transcript'
            ? 'Source-library item attached as the current editorial transcript.'
            : 'Source-library item attached and selected as the current input.';
      }
      if (!onpick) await onadded(message);
      onclose();
    } catch (caught) {
      const stopped = sending?.signal.aborted;
      error = stopped
        ? ''
        : [
            errorMessage(caught),
            sending && file ? uploadFailure(caught, file) : ''
          ]
            .filter(Boolean)
            .join(' ');
    } finally {
      busy = false;
      sending = undefined;
    }
  }

  $effect(() => {
    if (mode === 'reuse' && !sourcesRequested) void loadSources();
  });
</script>

<svelte:window
  onbeforeunload={(event) => {
    if (busy) event.preventDefault();
  }}
/>

<div
  class="fixed inset-0 z-[80] grid place-items-center bg-black/40 p-4 backdrop-blur-sm"
  role="presentation"
  onclick={(event) => event.target === event.currentTarget && close()}
>
  <!-- svelte-ignore a11y_no_noninteractive_element_to_interactive_role -->
  <section
    use:modalFocus={{ onclose: close }}
    class="surface max-h-[92vh] w-full max-w-3xl overflow-y-auto rounded-[1.8rem] p-6 sm:p-8"
    role="dialog"
    aria-modal="true"
    aria-labelledby="add-source-title"
  >
    <header class="flex items-start justify-between gap-4">
      <div>
        <h2 id="add-source-title" class="mt-1 text-2xl font-semibold">
          Add a source
        </h2>
        <p class="muted mt-2 text-sm">
          {onpick
            ? 'Upload or choose a managed replacement. The current project is unchanged until you confirm.'
            : allowTranscriptRole
              ? 'Attach the recording to edit or a timed transcript to guide it. Earlier source history remains available.'
              : 'The new source becomes current; earlier sources and their artifact histories remain available.'}
        </p>
      </div>
      <button
        onclick={close}
        aria-label="Close source picker"
        class="rounded-xl p-2"><X size={20} /></button
      >
    </header>
    {#if error}<p
        role="alert"
        class="mt-5 rounded-xl bg-[var(--danger-soft)] p-3 text-sm text-[var(--danger)]"
      >
        {error}
      </p>{/if}
    {#if allowTranscriptRole}<fieldset class="mt-6">
        <legend class="text-sm font-semibold">Use this source as</legend>
        <div class="mt-2 grid gap-2 sm:grid-cols-2">
          <label class="source-role selection-tile"
            ><input
              type="radio"
              name={`${radioGroupId}-source-role`}
              bind:group={role}
              value="primary"
            /><span
              ><strong>Recording</strong><small
                >The video that will be cut.</small
              ></span
            ></label
          ><label class="source-role selection-tile"
            ><input
              type="radio"
              name={`${radioGroupId}-source-role`}
              bind:group={role}
              value="transcript"
            /><span
              ><strong>Captions</strong><small
                >Zoom VTT, SRT, or another timed transcript.</small
              ></span
            ></label
          >
        </div>
      </fieldset>{/if}
    <div class="mt-6 grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
      {#each choices.filter((choice) => (!appState.projectLink || choice.id === 'upload') && (!onpick || choice.id !== 'url') && (role !== 'media' || ['upload', 'reuse'].includes(choice.id)) && (role === 'transcript' ? choice.id !== 'url' : !allowTranscriptRole || choice.id !== 'paste')) as choice}{@const Icon =
          choice.icon}<button
          onclick={() => (mode = choice.id)}
          class:active={mode === choice.id}
          class="source-mode"
          ><Icon size={18} /><span
            ><strong>{choice.label}</strong><small>{choice.description}</small
            ></span
          ></button
        >{/each}
    </div>
    <div class="mt-5 rounded-2xl border border-[var(--line)] p-5">
      {#if mode === 'upload'}
        <label class="text-sm font-semibold"
          >{allowTranscriptRole
            ? role === 'transcript'
              ? 'Caption file'
              : 'Video file'
            : 'Source file'}<input
            type="file"
            accept={allowTranscriptRole
              ? role === 'transcript'
                ? '.srt,.vtt,.txt,text/plain,text/vtt,application/x-subrip'
                : ACCEPT_VIDEO
              : undefined}
            bind:files
            class="input mt-2 block w-full"
          /></label
        >
      {:else if mode === 'paste'}
        <label class="text-sm font-semibold"
          >Source name<input
            bind:value={pastedName}
            class="input mt-2 w-full"
          /></label
        >
        <label class="mt-4 block text-sm font-semibold"
          >Text<textarea
            bind:this={pastedTextArea}
            bind:value={pastedText}
            rows="8"
            placeholder="Paste text here…"
            class="input mt-2 w-full"></textarea></label
        >
        <div class="mt-2">
          <SearchReplaceBar
            texts={[pastedText]}
            onreplace={(updates) => {
              if (updates[0]) pastedText = updates[0].text;
            }}
            onnavigate={(match) => showMatch(pastedTextArea, match)}
            onedit={(match) => editMatch(pastedTextArea, match)}
            label="pasted source"
          />
        </div>
      {:else if mode === 'url'}
        <label class="text-sm font-semibold"
          >Public media URL<input
            bind:value={sourceUrl}
            type="url"
            placeholder="https://www.youtube.com/watch?v=…"
            class="input mt-2 w-full"
          /></label
        >
        <p class="muted mt-3 text-xs leading-relaxed">
          Pandrator uses yt-dlp for supported public video and audio sites.
          Playlists are not downloaded automatically.
        </p>
      {:else}
        <label class="text-sm font-semibold"
          >Reusable source<select
            bind:value={sourceAssetId}
            disabled={sourcesBusy}
            class="input mt-2 w-full"
            ><option value="">No source-library items available</option
            >{#each compatibleSources as source}<option value={source.id}
                >{source.display_name} · {source.kind}</option
              >{/each}</select
          ></label
        >
        {#if sourcesBusy}<p role="status" class="muted mt-3 text-sm">
            Loading sources…
          </p>{/if}
        {#if sourcesError}<p
            role="alert"
            class="mt-3 text-sm text-[var(--danger)]"
          >
            {sourcesError}
            <button class="underline" onclick={() => loadSources()}
              >Retry</button
            >
          </p>{/if}
      {/if}
      {#if misfit}<p role="alert" class="mt-4 text-sm">
          {misfit.message}
          {#if misfit.instead}Create a new project for it.{/if}
        </p>{/if}
      {#if busy && ['upload', 'paste'].includes(mode)}<div class="mt-5">
          <div class="mb-1.5 flex items-center justify-between gap-3 text-xs">
            <span class="muted">{progressDetail}</span><span
              class="muted tabular-nums"
              >{Math.round(Math.max(0, Math.min(1, progress)) * 100)}%</span
            >
          </div>
          <div
            class="h-2 overflow-hidden rounded-full bg-[var(--line)]"
            role="progressbar"
            aria-label="Source upload progress"
            aria-valuemin="0"
            aria-valuemax="100"
            aria-valuenow={Math.round(Math.max(0, Math.min(1, progress)) * 100)}
          >
            <div
              class="h-full bg-[var(--accent)] transition-[width]"
              style={`width:${Math.max(0, Math.min(1, progress)) * 100}%`}
            ></div>
          </div>
        </div>{/if}
    </div>
    {#if closeRefused && busy}<p role="status" class="mt-4 text-sm">
        The source is still being added. This window closes by itself when it is
        done.{#if sending}
          Stop the upload if you do not want it.{/if}
      </p>{/if}
    <footer class="mt-6 flex justify-end gap-2">
      {#if sending}<button
          onclick={() => sending?.abort()}
          class="rounded-xl border border-[var(--line)] px-4 py-2.5 text-sm font-semibold"
          >Stop upload</button
        >{:else}<button
          onclick={onclose}
          disabled={busy}
          class="rounded-xl border border-[var(--line)] px-4 py-2.5 text-sm font-semibold"
          >Cancel</button
        >{/if}<button
        onclick={add}
        disabled={busy || !valid()}
        class="flex items-center gap-2 rounded-xl bg-[var(--action-bg)] px-4 py-2.5 text-sm font-semibold text-white disabled:opacity-40"
        >{#if busy}<LoaderCircle class="animate-spin" size={16} />{:else}<Upload
            size={16}
          />{/if}
        {busy
          ? 'Adding…'
          : onpick
            ? 'Review replacement'
            : 'Add and select'}</button
      >
    </footer>
  </section>
</div>

<style>
  .source-mode {
    display: flex;
    align-items: flex-start;
    gap: 0.6rem;
    border: 1px solid var(--line);
    border-radius: 1rem;
    padding: 0.9rem;
    text-align: left;
  }
  .source-mode.active {
    border-color: var(--accent);
    background: var(--accent-soft);
  }
  .source-role {
    display: flex;
    gap: 0.65rem;
    border-radius: 0.9rem;
    padding: 0.8rem;
  }
  .source-role strong,
  .source-role small {
    display: block;
  }
  .source-role small {
    margin-top: 0.15rem;
    color: var(--muted);
    font-size: 0.8125rem;
  }
  .source-mode :global(svg) {
    margin-top: 0.1rem;
    flex: none;
    color: var(--accent);
  }
  .source-mode strong,
  .source-mode small {
    display: block;
  }
  .source-mode strong {
    font-size: 0.8rem;
  }
  .source-mode small {
    margin-top: 0.2rem;
    color: var(--muted);
    font-size: 0.8125rem;
    line-height: 1.35;
  }
</style>
