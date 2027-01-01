<script lang="ts">
  import { errorMessage } from '$lib/errors';
  import {
    Check,
    Copy,
    FileAudio,
    FileText,
    History,
    Plus,
    Trash2
  } from '@lucide/svelte';
  import { page } from '$app/state';
  import { onMount } from 'svelte';
  import { ApiError } from '$lib/api';
  import { sessionApi } from '$lib/domain-api';
  import type { SessionSource } from '$lib/api-models';
  import type { PreviewableArtifact } from '$lib/artifact-display';
  import AddSourceDialog from '$lib/AddSourceDialog.svelte';
  import type PdfEditor from '$lib/PdfEditor.svelte';
  let PdfEditorComponent = $state<typeof PdfEditor | null>(null);
  async function openPdf(source: { id: string; filename: string }) {
    try {
      PdfEditorComponent ??= (await import('$lib/PdfEditor.svelte')).default;
      pdf = source;
    } catch (caught) {
      error = errorMessage(caught);
    }
  }
  import ArtifactPreview from '$lib/ArtifactPreview.svelte';
  import {
    invalidates,
    invalidationBus,
    type InvalidationBatch
  } from '$lib/invalidation';
  import { oneReading } from '$lib/one-reading';
  import {
    useSessionContext,
    useSourceSessionContext
  } from '$lib/session-context';

  const sessionId = String(page.params.id);
  const contexts = [useSourceSessionContext(), useSessionContext()];
  // The record that the header shows and changes, so both know its revision.
  const context = $derived(
    contexts.find((item) => item.session?.id === sessionId) ?? contexts[0]
  );
  let sources = $state<SessionSource[]>([]);
  const mediaEditWorkspace = $derived(
    context.session?.workflow_kind === 'media_edit'
  );
  let error = $state('');
  let message = $state('');
  let pdf = $state<{ id: string; filename: string } | null>(null);
  let preview = $state<PreviewableArtifact | null>(null);
  let sourceDialog = $state(false);
  let copiedSourceId = $state('');

  async function load() {
    sources = (await sessionApi.sources(sessionId)).items;
  }
  let actions = 0;
  /** First the project as it is now: whoever reads the message may go on at once. */
  async function report(text: string) {
    const action = ++actions;
    await Promise.all([load(), context.reload()]).finally(() => {
      // A later action has the last word.
      if (action === actions) message = text;
    });
  }
  async function makeCurrent(source: SessionSource) {
    if (!context.session) return;
    error = '';
    try {
      await sessionApi.attachSource(
        sessionId,
        source.id,
        context.session.revision,
        source.attachment.role
      );
      await report(
        `${source.display_name} is now the current ${source.attachment.role} source.`
      );
    } catch (caught) {
      error = errorMessage(caught);
      // The next attempt has to start from the project as it is now.
      if (caught instanceof ApiError && caught.status === 409)
        await context.reload().catch(() => undefined);
    }
  }
  async function detach(source: SessionSource) {
    if (
      !confirm(
        `Detach ${source.display_name} from this project? The library source and managed file will be preserved.`
      )
    )
      return;
    error = '';
    try {
      await sessionApi.detachSource(
        sessionId,
        source.attachment.id,
        source.attachment.revision
      );
      await report(
        'Source detached. Its library record and file were preserved.'
      );
    } catch (caught) {
      error = errorMessage(caught);
    }
  }
  async function sourceAdded(value: string) {
    message = value;
    await report(value);
  }
  // `path` is the absolute managed file; older payloads may only carry the
  // original `external_path`.
  function sourceFilePath(source: SessionSource) {
    const managed = String(source.path ?? '').trim();
    if (managed) return managed;
    return String(source.external_path ?? '').trim();
  }
  function sourceOriginalPath(source: SessionSource) {
    const preferred = sourceFilePath(source);
    const external = String(source.external_path ?? '').trim();
    return external && external !== preferred ? external : '';
  }
  async function copySourcePath(source: SessionSource) {
    const path = sourceFilePath(source);
    if (!path) return;
    let field: HTMLTextAreaElement | null = null;
    try {
      let copied = false;
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(path);
        copied = true;
      } else {
        field = document.createElement('textarea');
        field.value = path;
        field.style.position = 'fixed';
        field.style.opacity = '0';
        document.body.append(field);
        field.select();
        copied = document.execCommand('copy');
      }
      if (!copied)
        throw new Error('Clipboard copy was rejected by the browser.');
      copiedSourceId = source.id;
      message = `Source path copied for ${source.display_name}.`;
      window.setTimeout(() => {
        if (copiedSourceId === source.id) copiedSourceId = '';
      }, 1800);
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      field?.remove();
    }
  }

  onMount(() => {
    load().catch((caught) => (error = errorMessage(caught)));
    const readAgain = oneReading(load);
    const refresh = (batch: InvalidationBatch) => {
      if (invalidates(batch, 'sources', sessionId)) void readAgain();
    };
    const unsubscribe = invalidationBus.subscribe(refresh);
    return unsubscribe;
  });
</script>

<div>
  <div class="flex flex-wrap items-end justify-between gap-4">
    <div>
      <h2 class="text-2xl font-semibold">Sources and versions</h2>
      <p class="muted mt-2">
        Every attachment remains inspectable. Selecting an earlier source
        changes the current input without overwriting or deleting later files.
      </p>
    </div>
    <button
      onclick={() => (sourceDialog = true)}
      class="flex items-center gap-2 rounded-xl bg-[var(--action-bg)] px-4 py-2.5 text-sm font-semibold text-white"
      ><Plus size={16} /> Add source</button
    >
  </div>
  {#if error}<p
      class="mt-4 rounded-xl bg-[var(--danger-soft)] p-3 text-sm text-[var(--danger)]"
    >
      {error}
    </p>{/if}{#if message}<p
      class="mt-4 rounded-xl bg-[var(--accent-soft)] p-3 text-sm"
    >
      {message}
    </p>{/if}
  <div class="mt-6 grid grid-cols-1 gap-4 md:grid-cols-2">
    {#each sources as source}
      <article
        class:stale={!source.attachment.is_current}
        class="surface rounded-2xl p-5"
      >
        <div class="flex items-start gap-3">
          <div
            class="grid size-10 place-items-center rounded-xl bg-[var(--accent-soft)] text-[var(--accent)]"
          >
            {#if source.kind.match(/mp3|wav|flac|mp4|mkv/)}<FileAudio
                size={18}
              />{:else}<FileText size={18} />{/if}
          </div>
          <div class="min-w-0 flex-1">
            <h3 class="truncate font-semibold">{source.display_name}</h3>
            <div class="muted mt-1 text-xs">
              {source.kind} · {source.attachment.role}
            </div>
            <div class="mt-2 flex flex-wrap gap-2 text-xs font-semibold">
              <span class:current={source.attachment.is_current} class="badge"
                >{source.attachment.is_current
                  ? 'Current input'
                  : 'Previous version'}</span
              ><span class="badge">Record revision {source.revision}</span><span
                class="badge"
                >{source.reference_count} project reference{source.reference_count ===
                1
                  ? ''
                  : 's'}</span
              >
            </div>
            {#if sourceFilePath(source)}{@const filePath =
                sourceFilePath(source)}{@const originalPath =
                sourceOriginalPath(source)}
              <div class="mt-2 flex min-w-0 items-center gap-1.5 text-xs">
                <code class="min-w-0 flex-1 truncate font-mono" title={filePath}
                  >{filePath}</code
                ><button
                  onclick={() => copySourcePath(source)}
                  class="action shrink-0"
                  title="Copy source file path"
                  aria-label={`Copy source path for ${source.display_name}`}
                  >{#if copiedSourceId === source.id}<Check
                      size={14}
                    />{:else}<Copy size={14} />{/if}</button
                >
              </div>
              {#if originalPath}<p
                  class="muted mt-1 min-w-0 truncate text-xs"
                  title={originalPath}
                >
                  Original file: {originalPath}
                </p>{/if}{/if}
          </div>
          <History size={16} />
        </div>
        <div class="mt-4 flex flex-wrap gap-2">
          {#if source.artifact_id}<button
              onclick={() =>
                (preview = {
                  ...source,
                  id: source.artifact_id,
                  role: 'source',
                  relative_path: source.display_name
                })}
              class="action">Preview</button
            >{/if}{#if !source.attachment.is_current}<button
              onclick={() => makeCurrent(source)}
              class="action primary">Make current</button
            >{/if}{#if source.kind === 'pdf'}<button
              onclick={() =>
                void openPdf({
                  id: source.artifact_id,
                  filename: source.display_name
                })}
              class="action">Preprocess PDF</button
            >{/if}<button onclick={() => detach(source)} class="action danger"
            ><Trash2 size={14} /> Detach</button
          >
        </div>
      </article>
    {:else}<button
        onclick={() => (sourceDialog = true)}
        class="muted col-span-full rounded-2xl border border-dashed border-[var(--line)] p-10 text-center"
        ><Plus class="mx-auto mb-2" />Add the first source for this project.</button
      >{/each}
  </div>
</div>
{#if sourceDialog}<AddSourceDialog
    {sessionId}
    allowTranscriptRole={mediaEditWorkspace}
    onclose={() => (sourceDialog = false)}
    onadded={sourceAdded}
  />{/if}
{#if pdf && PdfEditorComponent}<PdfEditorComponent
    {sessionId}
    source={pdf}
    onclose={() => (pdf = null)}
  />{/if}
{#if preview}<ArtifactPreview
    artifact={preview}
    onclose={() => (preview = null)}
  />{/if}

<style>
  .stale {
    opacity: 0.7;
  }
  .action {
    display: flex;
    align-items: center;
    gap: 0.35rem;
    border: 1px solid var(--line);
    border-radius: 0.65rem;
    padding: 0.5rem 0.7rem;
    font-size: 0.8125rem;
    font-weight: 650;
  }
  .action.primary {
    background: var(--action-bg);
    color: white;
  }
  .action.primary:hover {
    background: var(--action-hover);
  }
  .action.danger {
    color: var(--danger);
  }
  .badge {
    border-radius: 999px;
    background: var(--paper);
    padding: 0.25rem 0.5rem;
    color: var(--muted);
  }
  .badge.current {
    background: var(--accent-soft);
    color: var(--accent);
  }
</style>
