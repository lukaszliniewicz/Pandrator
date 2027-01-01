<script lang="ts">
  import { apiTimestamp } from './run-metrics';
  import type { ApiSchema } from './api';
  import { ApiError, typedApiJson } from './api';
  import { formatBytes } from './artifact-display';
  import { errorMessage } from './errors';
  import { projectLinkUrl } from './project-link-context';

  type Files = ApiSchema<'ProjectExportFiles'>;
  type File = Files['items'][number];

  let {
    projectId,
    made,
    ondelete
  }: {
    projectId: string;
    /** The ZIP that has just become ready. */
    made: string | null | undefined;
    ondelete: (artifactId: string) => void;
  } = $props();
  let files = $state<File[]>([]);
  let error = $state('');

  const when = (file: File) =>
    new Date(apiTimestamp(file.created_at)).toLocaleString();

  $effect(() => {
    void made;
    const id = projectId;
    void typedApiJson<
      '/api/v1/translation-projects/{projectId}/exports',
      'get',
      Files
    >('/api/v1/translation-projects/{projectId}/exports', 'get', {
      path: { projectId: id }
    })
      .then((answer) => {
        if (id === projectId) files = answer.items;
      })
      .catch((caught) => {
        // A project that has just been deleted has no ZIPs either.
        if (!(caught instanceof ApiError && caught.status === 404))
          error = errorMessage(caught);
      });
  });

  async function remove(file: File) {
    if (
      !window.confirm(
        `Delete the ZIP of ${when(file)} (${formatBytes(file.size_bytes)}) for good? The exports of the languages stay.`
      )
    )
      return;
    error = '';
    try {
      const answer = await typedApiJson<
        '/api/v1/translation-projects/{projectId}/exports/{artifactId}',
        'delete',
        Files
      >(
        '/api/v1/translation-projects/{projectId}/exports/{artifactId}',
        'delete',
        { path: { projectId, artifactId: file.artifact_id } }
      );
      files = answer.items;
      ondelete(file.artifact_id);
    } catch (caught) {
      error = errorMessage(caught);
    }
  }
</script>

{#if files.length}
  <div class="mt-5 border-t border-[var(--line)] pt-4">
    <h4 class="font-semibold">ZIPs of this project</h4>
    <ul class="mt-2 space-y-2 text-sm">
      {#each files as file (file.artifact_id)}<li
          class="flex flex-wrap items-center gap-x-4 gap-y-1"
        >
          <a
            class="font-semibold text-[var(--accent)]"
            href={projectLinkUrl(
              `/api/v1/artifacts/${file.artifact_id}/content`
            )}
            download>{when(file)}</a
          ><span class="muted">{formatBytes(file.size_bytes)}</span><button
            type="button"
            class="font-semibold text-[var(--danger)]"
            aria-label={`Delete the ZIP of ${when(file)}`}
            onclick={() => remove(file)}>Delete</button
          >
        </li>{/each}
    </ul>
  </div>
{/if}
{#if error}<p class="mt-3 text-sm text-[var(--danger)]" role="alert">
    {error}
  </p>{/if}
