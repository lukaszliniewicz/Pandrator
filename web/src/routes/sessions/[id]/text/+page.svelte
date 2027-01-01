<script lang="ts">
  import { apiTimestamp } from '$lib/run-metrics';
  import { projectLinkUrl } from '$lib/project-link-context';
  import { page } from '$app/state';
  import {
    Clock3,
    Columns3,
    Download,
    Eye,
    FileText,
    History,
    SlidersHorizontal
  } from '@lucide/svelte';
  import { sessionApi } from '$lib/domain-api';
  import type { ArtifactRecord, DocumentRecord } from '$lib/api-models';
  import ArtifactPreview from '$lib/ArtifactPreview.svelte';
  import SettingsPanel from '$lib/SettingsPanel.svelte';
  import SubtitleReview from '$lib/SubtitleReview.svelte';
  import { artifactFilename, formatBytes } from '$lib/artifact-display';
  import { errorMessage } from '$lib/errors';
  import { selectedDisplayArtifact } from '$lib/subtitle-review-selection';

  const sessionId = $derived(String(page.params.id));
  let documents = $state<DocumentRecord[]>([]);
  let reviewArtifactId = $state('');
  let activeTab = $state<'settings' | 'history'>('settings');
  let preview = $state<ArtifactRecord | null>(null);
  let error = $state('');
  let request = 0;
  let openedReviewRequest = $state('');
  let selectedArtifactId = $state('');
  let openingReview = $state(false);

  async function load(id = sessionId) {
    const current = ++request;
    try {
      const [result, workflow] = await Promise.all([
        sessionApi.documents(id),
        sessionApi.workflow(id)
      ]);
      if (current === request && id === sessionId) {
        documents = result.items;
        selectedArtifactId = selectedDisplayArtifact(documents, workflow);
        error = '';
      }
    } catch (caught) {
      if (current === request && id === sessionId) error = errorMessage(caught);
    }
  }

  function duration(value: number) {
    if (!value) return '';
    const total = Math.round(value / 1000);
    const minutes = Math.floor(total / 60);
    return `${minutes}:${String(total % 60).padStart(2, '0')}`;
  }

  async function openReview() {
    if (openingReview) return;
    const id = sessionId;
    openingReview = true;
    await load(id);
    if (id === sessionId && !error) {
      reviewArtifactId = selectedArtifactId;
      if (!reviewArtifactId)
        error = 'No selected written subtitle revision is available.';
    }
    openingReview = false;
  }

  function previewRevision(artifact: ArtifactRecord) {
    const role = artifact.raw_role ?? artifact.role;
    if (
      ['transcription', 'correction', 'translation', 'tts_optimized'].includes(
        role
      )
    ) {
      reviewArtifactId = artifact.id;
      return;
    }
    preview = artifact;
  }

  $effect(() => {
    const id = sessionId;
    documents = [];
    reviewArtifactId = '';
    preview = null;
    activeTab = 'settings';
    openedReviewRequest = '';
    selectedArtifactId = '';
    void load(id);
  });
  $effect(() => {
    const requested = page.url.searchParams.get('review');
    const key = `${sessionId}:${requested}`;
    if (!requested || openedReviewRequest === key) return;
    if (
      documents.some((document) =>
        document.revisions.some(
          (revision) => revision.artifact?.id === requested
        )
      )
    ) {
      openedReviewRequest = key;
      reviewArtifactId = requested;
    }
  });
</script>

<div class="space-y-5">
  {#if error}<p
      role="alert"
      class="rounded-xl bg-[var(--danger-soft)] p-4 text-sm text-[var(--danger)]"
    >
      {error}
    </p>{/if}
  <div class="flex flex-wrap items-end justify-between gap-4">
    <div>
      <h2 class="text-2xl font-semibold">Text and subtitles</h2>
      <p class="muted mt-2">
        Correction creates a same-language asset; translation and TTS
        optimization remain independent transformations.
      </p>
    </div>
    <button
      onclick={openReview}
      disabled={openingReview ||
        !documents.some((item) =>
          ['transcription', 'correction', 'translation'].includes(item.stage)
        )}
      class="flex items-center gap-2 rounded-xl bg-[var(--action-bg)] px-4 py-2.5 text-sm font-semibold text-white disabled:opacity-40"
      ><Columns3 size={16} />
      {openingReview ? 'Opening…' : 'Compare subtitles'}</button
    >
  </div>

  <nav
    class="inline-flex rounded-xl border border-[var(--line)] bg-[var(--paper-strong)] p-1"
    aria-label="Text workspace sections"
  >
    <button
      onclick={() => (activeTab = 'settings')}
      class:active={activeTab === 'settings'}
      ><SlidersHorizontal size={15} /> Settings</button
    >
    <button
      onclick={() => (activeTab = 'history')}
      class:active={activeTab === 'history'}
      ><History size={15} /> Document history
      <span>{documents.length}</span></button
    >
  </nav>

  {#if activeTab === 'settings'}
    <div class="space-y-5">
      <SettingsPanel
        {sessionId}
        section="text"
        title="Text processing"
        collapsible
      />
      <SettingsPanel
        {sessionId}
        section="stt"
        title="Speech recognition and VAD"
        collapsible
      />
      <SettingsPanel
        {sessionId}
        section="subtitles"
        title="Subtitle composition"
        description="Viewer-facing cue limits are independent from dubbing speech blocks."
        collapsible
      />
      <SettingsPanel
        {sessionId}
        section="correction"
        title="Subtitle correction"
        description="Creates a same-language revision intended to be proper subtitles."
        collapsible
      />
      <SettingsPanel
        {sessionId}
        section="translation"
        title="Translation"
        description="May translate directly from source or from a corrected revision."
        collapsible
      />
    </div>
  {:else}
    <section class="surface rounded-2xl p-5">
      <div class="section-label">Document history</div>
      <p class="muted mt-2 text-sm">
        Documents are collapsed by default. Expand one to inspect its revisions
        and managed files.
      </p>
      <div class="mt-4 space-y-2">
        {#each documents.slice().reverse() as document}
          <details class="history-item">
            <summary>
              <span class="icon"><FileText size={18} /></span>
              <span class="min-w-0 flex-1"
                ><strong class="capitalize"
                  >{document.stage.replaceAll('_', ' ')}</strong
                ><small
                  >{document.language ?? 'Language unspecified'} · {document
                    .revisions.length} revision(s)</small
                ></span
              >
              <span class="muted hidden text-right text-xs sm:block"
                ><Clock3 class="inline" size={13} />
                {new Date(
                  apiTimestamp(
                    document.revisions[0]?.created_at ?? document.created_at
                  )
                ).toLocaleString()}</span
              >
            </summary>
            <div class="revision-list">
              {#each document.revisions as revision}
                <article>
                  <div class="min-w-0 flex-1">
                    <div class="flex flex-wrap items-center gap-2">
                      <strong>Revision {revision.revision_number}</strong
                      >{#if revision.id === document.active_revision_id}<span
                          class="badge">Current</span
                        >{/if}{#if revision.reviewed}<span
                          class="badge reviewed">Reviewed</span
                        >{/if}
                    </div>
                    <div class="muted mt-1 flex flex-wrap gap-x-2 text-xs">
                      <time datetime={revision.created_at}
                        >{new Date(
                          apiTimestamp(revision.created_at)
                        ).toLocaleString()}</time
                      ><span>· {revision.segment_count} segment(s)</span
                      >{#if revision.duration_ms}<span
                          >· {duration(revision.duration_ms)}</span
                        >{/if}{#if revision.artifact?.size_bytes != null}<span
                          >· {formatBytes(revision.artifact.size_bytes)}</span
                        >{/if}
                    </div>
                    {#if revision.artifact}<div
                        class="muted mt-1 truncate text-xs"
                      >
                        {artifactFilename(revision.artifact)} · {revision
                          .artifact.relative_path}
                      </div>{/if}
                  </div>
                  {#if revision.artifact}<div class="flex shrink-0 gap-1">
                      <button
                        onclick={() => previewRevision(revision.artifact!)}
                        class="tool"
                        title="Preview revision"
                        aria-label={`Preview revision ${revision.revision_number}`}
                        ><Eye size={15} /></button
                      ><a
                        href={projectLinkUrl(
                          `/api/v1/artifacts/${revision.artifact.id}/content`
                        )}
                        download={artifactFilename(revision.artifact)}
                        class="tool"
                        title="Download revision"
                        aria-label={`Download revision ${revision.revision_number}`}
                        ><Download size={15} /></a
                      >
                    </div>{/if}
                </article>
              {/each}
            </div>
          </details>
        {:else}
          <p class="muted py-8 text-center text-sm">
            Process a source to create the first document revision.
          </p>
        {/each}
      </div>
    </section>
  {/if}
</div>

{#if reviewArtifactId}<SubtitleReview
    {sessionId}
    primaryArtifactId={reviewArtifactId}
    {selectedArtifactId}
    onclose={() => (reviewArtifactId = '')}
    onsaved={() => load()}
  />{/if}
{#if preview}<ArtifactPreview
    artifact={preview}
    onclose={() => (preview = null)}
  />{/if}

<style>
  nav button {
    display: flex;
    align-items: center;
    gap: 0.4rem;
    border-radius: 0.6rem;
    padding: 0.5rem 0.75rem;
    font-size: 0.8125rem;
    font-weight: 700;
    color: var(--muted);
  }
  nav button.active {
    background: var(--accent-soft);
    color: var(--ink);
  }
  nav button span {
    border-radius: 999px;
    background: var(--line);
    padding: 0.05rem 0.35rem;
    font-size: 0.8125rem;
  }
  .history-item {
    overflow: hidden;
    border: 1px solid var(--line);
    border-radius: 0.85rem;
  }
  .history-item summary {
    display: flex;
    cursor: pointer;
    list-style: none;
    align-items: center;
    gap: 0.75rem;
    padding: 0.85rem 1rem;
  }
  .history-item summary::-webkit-details-marker {
    display: none;
  }
  .history-item summary:hover {
    background: var(--accent-soft);
  }
  .history-item summary small {
    display: block;
    margin-top: 0.15rem;
    font-size: 0.8125rem;
    color: var(--muted);
  }
  .icon {
    display: grid;
    height: 2.25rem;
    width: 2.25rem;
    flex: none;
    place-items: center;
    border-radius: 0.65rem;
    background: var(--accent-soft);
    color: var(--accent);
  }
  .revision-list {
    border-top: 1px solid var(--line);
    background: var(--paper);
    padding: 0.45rem;
  }
  .revision-list article {
    display: flex;
    align-items: center;
    gap: 0.75rem;
    border-bottom: 1px solid var(--line);
    padding: 0.75rem;
  }
  .revision-list article:last-child {
    border-bottom: 0;
  }
  .badge {
    border-radius: 999px;
    background: var(--accent-soft);
    padding: 0.15rem 0.4rem;
    font-size: 0.8125rem;
    font-weight: 750;
    color: var(--accent);
  }
  .badge.reviewed {
    background: var(--success-soft);
    color: var(--success);
  }
  .tool {
    display: grid;
    height: 2rem;
    width: 2rem;
    place-items: center;
    border: 1px solid var(--line);
    border-radius: 0.55rem;
  }
  .tool:hover {
    background: var(--accent-soft);
  }
</style>
