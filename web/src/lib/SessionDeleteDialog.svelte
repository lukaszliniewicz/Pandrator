<script lang="ts">
  import { onMount } from 'svelte';
  import { apiJson } from './api';
  import { formatBytes } from './artifact-display';
  import { errorMessage } from './errors';
  import { modalDialog } from './modal-dialog';
  import type { SessionRecord } from './api-models';
  let {
    session,
    onclose,
    ondeleted
  }: {
    session: SessionRecord;
    onclose: () => void;
    ondeleted: () => Promise<void>;
  } = $props();
  type Preview = {
    revision: number;
    impact_token: string;
    can_purge: boolean;
    blockers: string[];
    owned_file_count: number;
    owned_bytes: number;
    retained_shared_count: number;
    retained_project_exports?: {
      bundle_count: number;
      manifest_count: number;
      artifact_ids: string[];
    };
    scheduled_delete_at: string | null;
    /** Sources that no other project uses. They stay unless they are chosen. */
    own_sources?: { id: string; display_name: string; size_bytes: number }[];
  };
  let preview = $state<Preview | null>(null);
  let busy = $state(false);
  let error = $state('');
  let started = $state(false);
  let chosen = $state<string[]>([]);
  /** Why chosen sources are still there after the project has gone. */
  let kept = $state<string[]>([]);
  async function load() {
    try {
      preview = await apiJson<Preview>(`/sessions/${session.id}/purge-preview`);
      error = '';
    } catch (caught) {
      error = errorMessage(caught);
    }
  }
  async function remove() {
    if (!preview?.can_purge || busy) return;
    busy = true;
    error = '';
    try {
      const result = await apiJson<{
        state: string;
        error?: string;
        kept_sources?: { id: string; reason: string }[];
      }>(`/sessions/${session.id}/purge`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          expected_revision: preview.revision,
          impact_token: preview.impact_token,
          ...(chosen.length ? { delete_sources: chosen } : {})
        })
      });
      if (result.state !== 'complete') {
        started = true;
        throw new Error(
          result.error ||
            'Cleanup is incomplete. Retry to finish deleting the remaining files.'
        );
      }
      kept = (result.kept_sources ?? []).map(({ id, reason }) => {
        const source = preview?.own_sources?.find((item) => item.id === id);
        return `${source?.display_name ?? 'A source'}: ${reason}`;
      });
      await ondeleted();
      if (!kept.length) onclose();
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      busy = false;
    }
  }
  function blockerLabels(reasons: string[]) {
    const languages = reasons.find((reason) =>
      reason.startsWith('language_versions:')
    );
    // The languages hold on to the source in several ways; one sentence says it.
    const others = languages
      ? reasons.filter(
          (reason) =>
            !/^(language_versions|external_reference|delete_constraint):/.test(
              reason
            )
        )
      : reasons;
    const count = Number(languages?.split(':')[1]);
    return [
      ...(languages
        ? [
            count === 1
              ? 'One language version of this project is still there. Delete it permanently first.'
              : `${count} language versions of this project are still there. Delete them permanently first.`
          ]
        : []),
      ...new Set(others.map(blockerLabel))
    ];
  }
  const blockerLabel = (reason: string) =>
    reason.startsWith('unfinished:')
      ? 'This project has unfinished work. Finish or cancel it before deleting.'
      : reason.startsWith('external_reference:')
        ? 'Another item depends on this project. Remove that dependency before deleting.'
        : reason.startsWith('unsafe_path:') ||
            reason.startsWith('unmanaged_artifact:')
          ? 'Some files cannot be safely removed from managed storage.'
          : reason === 'not_trashed'
            ? 'Move this project to Trash first.'
            : reason.replaceAll('_', ' ');
  onMount(() => {
    void load();
  });
</script>

<dialog
  use:modalDialog={{ onclose: () => !busy && onclose() }}
  aria-labelledby="delete-session-title"
  class="compact-confirmation m-auto max-h-[calc(100dvh-2rem)] w-[min(34rem,calc(100vw-2rem))] overflow-y-auto rounded-2xl border border-[var(--line)] bg-[var(--paper)] p-6 text-[var(--ink)] backdrop:bg-black/40"
>
  <h2 id="delete-session-title" class="text-xl font-semibold">
    Delete project permanently?
  </h2>
  <p class="mt-3 break-words font-semibold">{session.name}</p>
  <p class="muted mt-2 text-sm">
    This removes the project and its owned recordings, text revisions, and
    managed files. You cannot restore it from Trash afterward.
  </p>
  {#if preview}
    <p class="mt-4 text-sm">
      {preview.owned_file_count} managed files · {(
        preview.owned_bytes /
        1024 /
        1024
      ).toFixed(1)} MB
    </p>
    <p class="muted mt-2 text-xs">
      Shared source and voice-library files, external originals, and
      independently saved exports are retained.
    </p>
    {#if preview.retained_shared_count > chosen.length}<p
        class="muted mt-2 text-xs"
      >
        {preview.retained_shared_count - chosen.length} shared files will be kept.
      </p>{/if}
    {#if preview.own_sources?.length}<fieldset
        class="mt-4 text-sm"
        disabled={busy || kept.length > 0}
      >
        <legend class="font-semibold"
          >Sources that only this project uses</legend
        >
        <p class="muted mt-1 text-xs">
          They stay in the source library. Tick those that you want to delete
          for good too.
        </p>
        {#each preview.own_sources as source (source.id)}<label
            class="mt-2 flex items-start gap-2"
            ><input
              class="mt-1"
              type="checkbox"
              value={source.id}
              bind:group={chosen}
            /><span class="min-w-0 break-words"
              >{source.display_name}
              <span class="muted">({formatBytes(source.size_bytes)})</span
              ></span
            ></label
          >{/each}
      </fieldset>{/if}
    {#if preview.retained_project_exports?.bundle_count || preview.retained_project_exports?.manifest_count}<p
        class="mt-3 text-sm"
      >
        Completed project exports retain a copy of this language's output:
        {preview.retained_project_exports?.bundle_count ?? 0} ZIP bundle(s) and
        {preview.retained_project_exports?.manifest_count ?? 0} manifest(s). Delete
        those exports separately if you also want to remove these copies.
      </p>{/if}
    {#if preview.blockers.length}<ul
        class="mt-4 list-disc space-y-2 pl-5 text-sm text-[var(--warning)]"
      >
        {#each blockerLabels(preview.blockers) as blocker}<li>
            {blocker}
          </li>{/each}
      </ul>{/if}
  {:else if !error}<p class="muted mt-4 text-sm" role="status">
      Checking files and dependencies…
    </p>{/if}
  {#if error}<p class="mt-4 text-sm text-[var(--danger)]" role="alert">
      {error}
    </p>
    <button class="btn mt-2" disabled={busy} onclick={load}
      >Refresh deletion preview</button
    >{/if}
  {#if started}<p class="mt-2 text-sm">
      Deletion has started. Retry cleanup to finish; this project can no longer
      be restored.
    </p>{/if}
  {#if kept.length}<div class="mt-4 text-sm" role="alert">
      <p>The project is deleted. These sources are still in the library:</p>
      <ul class="mt-2 list-disc pl-5">
        {#each kept as line}<li class="break-words">{line}</li>{/each}
      </ul>
    </div>{/if}
  <div class="mt-6 flex flex-wrap justify-end gap-3">
    <button class="btn" disabled={busy} onclick={onclose}
      >{started || kept.length ? 'Close' : 'Keep in Trash'}</button
    >
    {#if !kept.length}<button
        class="btn border-[var(--danger)] text-[var(--danger)]"
        disabled={busy || !preview?.can_purge}
        onclick={remove}
        >{busy
          ? 'Deleting…'
          : started
            ? 'Retry deletion'
            : 'Delete permanently'}</button
      >{/if}
  </div>
</dialog>
