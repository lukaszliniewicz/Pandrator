<script lang="ts">
  import { Download, Play } from '@lucide/svelte';
  import type { Snippet } from 'svelte';
  import ArtifactPreview from './ArtifactPreview.svelte';
  import { formatBytes } from './artifact-display';
  import type { PreviewableArtifact } from './artifact-display';
  import { projectLinkUrl } from './project-link-context';

  let {
    title,
    artifact,
    filename,
    durationMs = 0,
    more
  }: {
    title: string;
    artifact: PreviewableArtifact;
    /** What it is called when it is downloaded. */
    filename: string;
    durationMs?: number;
    /** Other files that belong to it. */
    more?: Snippet;
  } = $props();

  let playing = $state(false);
  const length = $derived.by(() => {
    const seconds = Math.round(durationMs / 1000);
    const rest = String(seconds % 60).padStart(2, '0');
    const minutes = Math.floor(seconds / 60);
    return minutes < 60
      ? `${minutes}:${rest}`
      : `${Math.floor(minutes / 60)}:${String(minutes % 60).padStart(2, '0')}:${rest}`;
  });
  const details = $derived(
    [
      filename,
      durationMs ? length : '',
      artifact.size_bytes ? formatBytes(artifact.size_bytes) : ''
    ]
      .filter(Boolean)
      .join(' · ')
  );
</script>

<section
  aria-label={title}
  class="surface flex flex-wrap items-center gap-3 rounded-2xl p-4"
>
  <div class="mr-auto min-w-0">
    <h3 class="text-sm font-semibold">{title}</h3>
    <p class="muted mt-1 text-xs break-words">{details}</p>
  </div>
  <button
    type="button"
    class="btn btn-sm btn-primary"
    onclick={() => (playing = true)}><Play size={14} /> Play</button
  >
  <a
    class="btn btn-sm btn-secondary"
    href={projectLinkUrl(
      `/api/v1/artifacts/${encodeURIComponent(artifact.id)}/content`
    )}
    download={filename}><Download size={14} /> Download</a
  >
  {@render more?.()}
</section>

{#if playing}<ArtifactPreview
    {artifact}
    displayName={filename}
    onclose={() => (playing = false)}
  />{/if}
