<script lang="ts">
  import { apiTimestamp } from './run-metrics';
  import { onMount } from 'svelte';
  import { apiJson, type ApiSchema } from './api';
  import { formatBytes } from './artifact-display';
  import { errorMessage } from './errors';

  type State = ApiSchema<'LibraryTasksState'>;
  type Backup = ApiSchema<'LibraryBackup'>;

  const STAGES: Record<NonNullable<State['running']>['stage'], string> = {
    counting: 'Looking through the files',
    files: 'Copying files',
    database: 'Copying the database',
    finishing: 'Finishing'
  };

  let library = $state<State | null>(null);
  let folder = $state('');
  let workOnly = $state(false);
  let keys = $state(false);
  let from = $state('');
  let seen = $state<Backup | null>(null);
  let busy = $state(false);
  let error = $state('');
  let stopped = $state(false);
  const running = $derived(library?.running ?? null);
  const waiting = $derived(library?.waiting_restore ?? null);
  const last = $derived(library?.last_backup ?? null);

  const when = (time: string) => new Date(apiTimestamp(time)).toLocaleString();

  /** Every call answers with how things stand, or with a reason why not. */
  async function ask(path: string, method = 'POST', body?: object) {
    busy = true;
    error = '';
    stopped = false;
    try {
      library = await apiJson<State>(`/library-copies${path}`, {
        method,
        body: body && JSON.stringify(body)
      });
      return true;
    } catch (caught) {
      error = errorMessage(caught);
      return false;
    } finally {
      busy = false;
    }
  }
  async function look() {
    busy = true;
    error = '';
    seen = null;
    try {
      seen = await apiJson<Backup>('/library-copies/look', {
        method: 'POST',
        body: JSON.stringify({ folder: from })
      });
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      busy = false;
    }
  }
  async function restore() {
    if (
      seen &&
      window.confirm(
        `Restore the library of ${when(seen.created_at)}? At the next start it takes the place of everything that is here now, for everyone who uses this Pandrator. The present library is kept beside it until you delete it.`
      ) &&
      (await ask('/restore', 'POST', { folder: from }))
    )
      seen = null;
  }
  async function deleteReplaced(name: string, bytes: number) {
    if (
      window.confirm(
        `Delete the library from before the restore (${formatBytes(bytes)}) for good? Look first whether the restored one has everything you need.`
      )
    )
      await ask(`/replaced/${name}`, 'DELETE');
  }
  async function stop() {
    const kind = running?.kind;
    if (await ask('/stop')) stopped = kind === 'backup';
  }

  onMount(() => {
    void ask('', 'GET').then(() => {
      folder = library?.last_backup?.folder ?? '';
      workOnly = library?.last_backup?.work_only ?? false;
      keys = library?.last_backup?.keys ?? false;
    });
    const timer = setInterval(async () => {
      if (!running) return;
      try {
        library = await apiJson<State>('/library-copies');
      } catch {
        // The next look, in two seconds, may succeed.
      }
    }, 2000);
    return () => clearInterval(timer);
  });
</script>

<section class="surface rounded-2xl p-6" aria-labelledby="library-backup">
  <h2 id="library-backup" class="mt-2 text-xl font-semibold">Backup</h2>
  <p class="mt-4 text-sm leading-relaxed">
    Copies the whole library into a folder, best on another disk: projects,
    sources, recordings, voices and settings. Everyone can go on working
    meanwhile. The next backup into the same folder copies only what is new.
  </p>
  {#if waiting}
    <div class="mt-5 text-sm" role="status">
      <p>
        The library of {when(waiting.created_at)} takes the place of this one when
        Pandrator is started again. What you do until then stays in the present library,
        which is kept beside it.
      </p>
      {#if waiting.error}<p class="mt-2 text-[var(--danger)]">
          The last start could not put it in place. {waiting.error}
        </p>{/if}
      <button
        type="button"
        class="btn btn-secondary mt-3"
        disabled={busy}
        onclick={stop}>Do not restore it</button
      >
    </div>
  {:else if running}
    <div class="mt-5 text-sm">
      <p role="status">
        {running.kind === 'delete'
          ? 'Deleting the earlier library'
          : STAGES[running.stage]}…
      </p>
      {#if running.kind !== 'delete'}
        <progress
          class="mt-2 h-2 w-full accent-[var(--accent)]"
          aria-label={running.kind === 'backup'
            ? 'Progress of the backup'
            : 'Progress of the restore'}
          max={running.total_bytes || 1}
          value={running.total_bytes ? running.done_bytes : undefined}
        ></progress>
        {#if running.total_bytes}<p class="muted mt-1 text-xs">
            {formatBytes(running.done_bytes)} of {formatBytes(
              running.total_bytes
            )}
          </p>{/if}
        <button
          type="button"
          class="btn btn-secondary mt-3"
          disabled={busy}
          onclick={stop}>Stop</button
        >
      {/if}
    </div>
  {:else if library}
    <label class="mt-5 block text-sm font-semibold"
      >Folder on the computer that runs Pandrator<input
        type="text"
        bind:value={folder}
        class="input mt-1 block w-full font-normal"
        spellcheck="false"
        autocomplete="off"
      /></label
    >
    <label class="mt-3 flex items-start gap-2 text-sm"
      ><input type="checkbox" class="mt-1" bind:checked={workOnly} /><span
        >Leave out what can be made again<span class="muted block text-xs"
          >Finished exports, joined narration, soundtracks and previews. An
          earlier backup in this folder loses them too.</span
        ></span
      ></label
    >
    <label class="mt-3 flex items-start gap-2 text-sm"
      ><input type="checkbox" class="mt-1" bind:checked={keys} /><span
        >Include the keys of your services<span class="muted block text-xs"
          >Anyone who has the backup can then use them. Keys in the password
          store of your system are never part of it.</span
        ></span
      ></label
    >
    <button
      type="button"
      class="btn btn-secondary mt-4"
      disabled={busy || !folder.trim()}
      onclick={() =>
        ask('/backup', 'POST', { folder, work_only: workOnly, keys })}
      >Back up now</button
    >
    {#if stopped}<p class="mt-3 text-sm" role="status">
        Stopped. What has been copied is used by the next backup.
      </p>{/if}
    {#if last}<p class="mt-3 text-sm">
        Last backup: {when(last.finished_at)}, {formatBytes(last.bytes)} in
        <span class="break-all">{last.folder}</span>.
        {#if last.missing}{last.missing}
          {last.missing === 1
            ? 'file that belongs to the library was'
            : 'files that belong to the library were'} no longer on the disk.{/if}
      </p>{/if}

    <details class="mt-5 text-sm">
      <summary class="cursor-pointer font-semibold">Restore a backup</summary>
      <label class="mt-3 block font-semibold"
        >Folder with the backup<input
          type="text"
          bind:value={from}
          oninput={() => (seen = null)}
          class="input mt-1 block w-full font-normal"
          spellcheck="false"
          autocomplete="off"
        /></label
      >
      <button
        type="button"
        class="btn btn-secondary mt-3"
        disabled={busy || !from.trim()}
        onclick={look}>Look at it</button
      >
      {#if seen}
        <p class="mt-3">
          The library of {when(seen.created_at)}, from Pandrator {seen.version}:
          {seen.projects}
          {seen.projects === 1 ? 'project' : 'projects'}, {formatBytes(
            seen.bytes
          )}{#if seen.work_only}, without exports, joined narration, soundtracks
            and previews{/if}. {seen.keys
            ? 'The keys of the services are in it.'
            : 'The keys of the services are not in it; the present ones stay.'}
        </p>
        <button
          type="button"
          class="btn btn-secondary mt-3"
          disabled={busy}
          onclick={restore}>Restore it at the next start</button
        >
      {/if}
    </details>
  {/if}
  {#each library?.replaced ?? [] as earlier (earlier.name)}
    {#if !running}
      <div class="mt-5 text-sm">
        <p>
          The library from before the restore is still in <span
            class="break-all">{earlier.name}</span
          >, in the library's folder, and takes {formatBytes(earlier.bytes)}.
        </p>
        <button
          type="button"
          class="btn btn-secondary mt-3"
          disabled={busy || waiting !== null}
          onclick={() => deleteReplaced(earlier.name, earlier.bytes)}
          >Delete it for good</button
        >
      </div>
    {/if}
  {/each}
  {#if error || library?.error}<p
      class="mt-3 text-sm text-[var(--danger)]"
      role="alert"
    >
      {error || library?.error}
    </p>{/if}
</section>
