<script lang="ts">
  import { apiTimestamp } from '$lib/run-metrics';
  import { page } from '$app/state';
  import { afterNavigate, goto } from '$app/navigation';
  import { onMount, tick, untrack } from 'svelte';
  import {
    ArchiveRestore,
    ArrowDown,
    ArrowUp,
    ChevronDown,
    CirclePlus,
    FileAudio,
    FileCheck2,
    FileText,
    Folder,
    MoreHorizontal,
    RefreshCw,
    Search,
    Trash2,
    Undo2,
    X
  } from '@lucide/svelte';
  import type { ArtifactRecord, SessionRecord } from '$lib/api-models';
  import { artifactApi, sessionApi } from '$lib/domain-api';
  import { appState } from '$lib/app-state.svelte';
  import { apiJson } from '$lib/api';
  import { errorMessage } from '$lib/errors';
  import { invalidates, invalidationBus } from '$lib/invalidation';
  import { oneReading } from '$lib/one-reading';
  import { artifactRoleLabel, formatBytes } from '$lib/artifact-display';
  import { WORKFLOW_LABELS } from '$lib/library-display';
  import { languageLabel } from '$lib/language-registry';
  import {
    folderPath,
    folderMembershipSourceId,
    libraryProjects,
    projectActivity,
    projectActivityStatus,
    projectHref,
    versionLanguageLabel,
    type LibraryProject,
    type ProjectFolderRecord
  } from '$lib/project-library';
  import { ProjectFoldersStore } from '$lib/project-folders-store.svelte';
  import ArtifactPreview from '$lib/ArtifactPreview.svelte';
  import NewSessionWizard from '$lib/NewSessionWizard.svelte';
  import ProjectSpace from '$lib/ProjectSpace.svelte';
  import SessionDeleteDialog from '$lib/SessionDeleteDialog.svelte';
  import ProjectFolders from '$lib/ProjectFolders.svelte';
  import ProjectFolderDialog from '$lib/ProjectFolderDialog.svelte';
  import ProjectFolderAssignment from '$lib/ProjectFolderAssignment.svelte';

  const folders = new ProjectFoldersStore(
    appState.collaborationEnabled ? appState.activeWorkspaceId : undefined
  );
  let items = $state<SessionRecord[]>([]);
  // What the person chose stands in the address, so that Back returns to it.
  const defaultSort = (folder: string) =>
    folder && folder !== 'unfiled' ? 'manual' : 'updated';
  const opened = (url: URL) =>
    Object.fromEntries(
      (url.searchParams.get('open') ?? '')
        .split(',')
        .filter(Boolean)
        .map((id) => [id, true])
    );
  const asked = page.url.searchParams;
  let search = $state(asked.get('q') ?? '');
  let workflowKind = $state(asked.get('kind') ?? '');
  let projectStatus = $state(asked.get('status') ?? '');
  let sort = $state(
    asked.get('sort') ?? defaultSort(asked.get('folder') ?? '')
  );
  let variantsExpanded = $state<Record<string, boolean>>(opened(page.url));
  let loading = $state(true);
  let request = 0;
  let showTrash = $state(asked.get('trash') === '1');
  let expanded = $state('');
  let files = $state<
    Record<
      string,
      { items: ArtifactRecord[]; total: number; recordings: number }
    >
  >({});
  let sizes = $state<Record<string, number>>({});
  let filesLoading = $state('');
  let filesError = $state('');
  let checking = $state('');
  type CheckedFile = { artifact_id: string; name: string | null };
  let checked = $state<{
    project: string;
    missing: CheckedFile[];
    changed: CheckedFile[];
    unchecked: CheckedFile[];
  } | null>(null);
  let error = $state('');
  let listError = '';
  let preview = $state<ArtifactRecord | null>(null);
  let wizard = $state(false);
  let deleteTarget = $state<SessionRecord | null>(null);
  let justTrashed = $state<SessionRecord | null>(null);
  let undoButton = $state<HTMLButtonElement>();
  let retentionEnabled = $state(false);
  let folderDialog = $state(false);
  let editFolder = $state<ProjectFolderRecord | null>(null);
  let assignTarget = $state<LibraryProject | null>(null);
  let ordering = $state(false);
  const selectedFolder = $derived(page.url.searchParams.get('folder') ?? '');
  const currentFolder = $derived(
    folders.value.items.find((folder) => folder.id === selectedFolder)
  );
  const allProjects = $derived(libraryProjects(items));
  const hasSizes = $derived(Object.keys(sizes).length > 0);
  const filtersActive = $derived(
    Boolean(search.trim() || workflowKind || projectStatus)
  );
  function matches(item: SessionRecord, name: string) {
    return (
      (!workflowKind || item.workflow_kind === workflowKind) &&
      (!projectStatus ||
        projectActivityStatus(item, appState.jobs) === projectStatus) &&
      `${name} ${item.name} ${versionLanguageLabel(item)} ${languageLabel(item.source_language)}`
        .toLowerCase()
        .includes(search.trim().toLowerCase())
    );
  }
  function projectSize(group: LibraryProject) {
    const parts = new Set([
      group.sourceId,
      ...group.versions.map((item) => item.id)
    ]);
    return [...parts].reduce((sum, id) => sum + (sizes[id] ?? 0), 0);
  }
  const groups = $derived.by(() => {
    const memberships = folders.value.memberships;
    const positions = new Map(
      memberships
        .filter((member) => member.folder_id === selectedFolder)
        .map((member) => [folderMembershipSourceId(member), member.position])
    );
    const filed = new Set(
      memberships.map((member) => folderMembershipSourceId(member))
    );
    return allProjects
      .filter(
        (group) =>
          (selectedFolder === '' ||
            (selectedFolder === 'unfiled'
              ? !filed.has(group.id)
              : positions.has(group.id))) &&
          group.versions.some((item) => matches(item, group.name))
      )
      .sort((a, b) => {
        if (sort === 'manual' && currentFolder)
          return (positions.get(a.id) ?? 0) - (positions.get(b.id) ?? 0);
        if (sort === 'name') return a.name.localeCompare(b.name);
        if (sort === 'size') return projectSize(b) - projectSize(a);
        const field = sort === 'created' ? 'created_at' : 'updated_at';
        return (
          Math.max(...b.versions.map((item) => apiTimestamp(item[field]))) -
          Math.max(...a.versions.map((item) => apiTimestamp(item[field])))
        );
      });
  });
  function address(folder = selectedFolder) {
    const params = new URLSearchParams(page.url.search);
    const values = {
      folder,
      q: search,
      kind: workflowKind,
      status: projectStatus,
      sort: sort === defaultSort(folder) ? '' : sort,
      trash: showTrash ? '1' : '',
      open: Object.keys(variantsExpanded)
        .filter((id) => variantsExpanded[id])
        .join(',')
    };
    for (const [name, value] of Object.entries(values))
      if (value) params.set(name, value);
      else params.delete(name);
    return `/sessions${params.size ? `?${params}` : ''}`;
  }
  const visit = (url: string, replaceState: boolean) =>
    goto(url, { replaceState, noScroll: true, keepFocus: true });
  /** Writes what was chosen into the address, without a new history entry. */
  const remember = () => void visit(address(), true);
  async function selectFolder(id: string) {
    sort = defaultSort(id);
    await visit(address(id), false);
  }
  // Back, Forward and links choose by the address; `remember` follows choices.
  afterNavigate(({ type, to }) => {
    if (type === 'goto' || type === 'enter' || to?.url.pathname !== '/sessions')
      return;
    const params = to.url.searchParams;
    search = params.get('q') ?? '';
    workflowKind = params.get('kind') ?? '';
    projectStatus = params.get('status') ?? '';
    sort = params.get('sort') ?? defaultSort(params.get('folder') ?? '');
    showTrash = params.get('trash') === '1';
    variantsExpanded = opened(to.url);
  });
  /** `quietly`: something changed elsewhere, and the list stays in use. */
  async function load(includeTrashed = showTrash, quietly = false) {
    const current = ++request;
    if (!quietly) {
      loading = true;
      error = '';
    }
    try {
      const [sessions, policy] = await Promise.all([
        sessionApi.list(
          includeTrashed,
          appState.collaborationEnabled ? appState.activeWorkspaceId : undefined
        ),
        apiJson<{ days: number | null }>('/session-trash-policy'),
        folders.load(true)
      ]);
      if (current === request) {
        items = sessions.items;
        // The list is there after all; what went wrong with an action stays.
        if (error === listError) error = '';
        listError = '';
        if (!quietly) void loadSizes();
        retentionEnabled = policy.days !== null;
      }
    } catch (caught) {
      // The list that is shown stays; the next change asks again.
      if (current === request && !quietly)
        error = listError = errorMessage(caught);
    } finally {
      if (current === request) loading = false;
    }
  }
  async function loadSizes() {
    try {
      sizes = await sessionApi.sizes();
    } catch {
      // The list is complete without them.
    }
  }
  function expand(id: string) {
    expanded = expanded === id ? '' : id;
    if (expanded) void loadFiles(id);
  }
  const FILES = 50;
  let filesRequest = 0;
  /** The files of a project, or the next ones; what is shown stays until the answer is there. */
  async function loadFiles(id: string, more = false) {
    const current = ++filesRequest;
    const shown = more ? files[id] : undefined;
    let known = shown?.items ?? [];
    filesLoading = id;
    filesError = '';
    try {
      const read = (offset: number, limit: number) =>
        artifactApi.list({ sessionId: id, limit, offset });
      let page = await read(known.length, FILES);
      const seen = new Set(known.map((item) => item.id));
      if (
        shown &&
        (page.total !== shown.total ||
          page.items.some((item) => seen.has(item.id)))
      ) {
        // Files came or went meanwhile, so every place has moved: read from the top.
        page = await read(0, Math.min(500, known.length + FILES));
        known = [];
      }
      if (current !== filesRequest) return;
      files[id] = {
        items: [...known, ...page.items],
        total: page.total ?? 0,
        recordings: page.single_recordings ?? 0
      };
    } catch (caught) {
      if (current === filesRequest) filesError = errorMessage(caught);
    } finally {
      if (current === filesRequest) filesLoading = '';
    }
  }
  async function trash(item: SessionRecord) {
    try {
      justTrashed = await sessionApi.trash(item.id, item.revision);
      await Promise.all([load(), appState.refreshSessions()]);
      // The button that was pressed has gone with its project.
      await tick();
      undoButton?.focus({ preventScroll: true });
    } catch (caught) {
      error = errorMessage(caught);
    }
  }
  async function restore(item: SessionRecord) {
    try {
      await sessionApi.restore(item.id, item.revision);
      if (justTrashed?.id === item.id) justTrashed = null;
      await Promise.all([load(), appState.refreshSessions()]);
    } catch (caught) {
      error = errorMessage(caught);
    }
  }
  async function checkFiles(item: SessionRecord) {
    if (checking) return;
    checking = item.id;
    checked = null;
    error = '';
    try {
      const { reports } = await sessionApi.checkFiles(item.id);
      checked = {
        project: item.name,
        missing: reports.filter((report) => report.status === 'missing'),
        changed: reports.filter((report) => report.status === 'changed'),
        unchecked: reports.filter(
          (report) => !['missing', 'changed'].includes(report.status)
        )
      };
      if (expanded === item.id) await loadFiles(item.id);
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      checking = '';
    }
  }
  async function move(group: LibraryProject, direction: number) {
    if (!currentFolder || ordering) return;
    const visibleIndex = groups.findIndex((item) => item.id === group.id);
    const neighbor = groups[visibleIndex + direction];
    if (!neighbor) return;
    const ids = folders.value.memberships
      .filter((member) => member.folder_id === currentFolder.id)
      .sort((a, b) => a.position - b.position)
      .map((member) => folderMembershipSourceId(member));
    const here = ids.indexOf(group.id),
      there = ids.indexOf(neighbor.id);
    if (here < 0 || there < 0) return;
    [ids[here], ids[there]] = [ids[there], ids[here]];
    ordering = true;
    try {
      await folders.reorder(currentFolder, ids);
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      ordering = false;
    }
  }
  function newFolder() {
    editFolder = null;
    folderDialog = true;
  }
  $effect(() => {
    const includeTrashed = showTrash;
    void untrack(() => load(includeTrashed));
  });
  onMount(() => {
    // It takes the place of a reading under way, so it has to do that one's work.
    const readAgain = oneReading(() => load(showTrash, !loading));
    return invalidationBus.subscribe((batch) => {
      if (!batch.progressOnly && invalidates(batch, 'sessions'))
        void readAgain();
    });
  });
</script>

<div class="mx-auto max-w-7xl">
  <header class="flex flex-wrap items-end justify-between gap-5">
    <div>
      <h1 class="mt-2 text-4xl font-semibold">Projects</h1>
      <p class="muted mt-3">
        Shared sources, language versions and course folders.
      </p>
    </div>
    <div class="flex flex-wrap items-center gap-3">
      <label class="flex items-center gap-2 text-sm font-semibold"
        ><input
          type="checkbox"
          bind:checked={
            () => showTrash,
            (value) => {
              showTrash = value;
              remember();
            }
          }
          class="accent-[var(--accent)]"
        />Show trash</label
      ><button onclick={() => (wizard = true)} class="btn btn-primary"
        ><CirclePlus size={17} />Add project</button
      >
    </div>
  </header>
  {#if showTrash}<p class="muted mt-4 text-sm">
      {retentionEnabled
        ? 'Automatic deletion follows each saved date while Pandrator is running. Unfinished work and shared dependencies can block cleanup.'
        : 'Automatic deletion is off. Projects remain recoverable until permanently deleted.'}
      <a class="underline" href="/settings#session-trash">Trash policy</a>
    </p>{/if}
  {#if error || folders.error}<div
      class="mt-5 rounded-xl border border-[var(--line)] bg-[var(--accent-soft)] p-3 text-sm"
      role="status"
    >
      {error || folders.error}
    </div>{/if}
  {#if checked}<div
      class="mt-5 rounded-xl border border-[var(--line)] p-3 text-sm"
      role="status"
    >
      {#if checked.missing.length || checked.changed.length || checked.unchecked.length}
        {@render checkedFiles(
          checked.missing,
          `gone from the data folder of “${checked.project}”. What Pandrator made can be made again; a source has to be imported again or taken from a backup.`
        )}
        {@render checkedFiles(
          checked.changed,
          `not as last saved in “${checked.project}”. Another program may have written to its folder.`
        )}
        {@render checkedFiles(
          checked.unchecked,
          `recorded at a place outside the data folder, so nothing could be checked in “${checked.project}”.`
        )}
      {:else}
        All files of “{checked.project}” are there, each with the size it was
        saved with.
      {/if}
    </div>{/if}
  <div class="mt-7 grid min-w-0 gap-5 lg:grid-cols-[15rem_minmax(0,1fr)]">
    <aside class="min-w-0">
      <ProjectFolders
        snapshot={folders.value}
        selected={selectedFolder}
        onselect={(id) => void selectFolder(id)}
        oncreate={newFolder}
      />
    </aside>
    <div class="min-w-0">
      {#if currentFolder}<div
          class="mb-4 flex flex-wrap items-center justify-between gap-3"
        >
          <div class="min-w-0">
            <p class="muted break-words text-xs">
              {folderPath(currentFolder, folders.value.items)}
            </p>
            <h2
              class="mt-1 flex items-center gap-2 break-words text-lg font-semibold"
            >
              <Folder size={19} class="shrink-0" />
              <span class="min-w-0 [overflow-wrap:anywhere]"
                >{currentFolder.name}</span
              >
            </h2>
          </div>
          <button
            class="btn btn-secondary"
            onclick={() => {
              editFolder = currentFolder!;
              folderDialog = true;
            }}>Edit folder</button
          >
        </div>{:else if selectedFolder === 'unfiled'}<h2
          class="mb-4 text-lg font-semibold"
        >
          Unfiled projects
        </h2>{:else if selectedFolder && !loading}<p
          class="mb-4 text-sm"
          role="alert"
        >
          This folder is unavailable. <button
            class="underline"
            onclick={() => selectFolder('')}>Show all projects</button
          >
        </p>{/if}
      <div
        class="flex items-center gap-3 rounded-xl border border-[var(--field-line)] bg-[var(--paper-strong)] px-4"
      >
        <Search class="muted shrink-0" size={17} /><input
          bind:value={
            () => search,
            (value) => {
              search = value;
              remember();
            }
          }
          aria-label="Search projects or languages"
          placeholder="Search projects or languages"
          class="w-full min-w-0 bg-transparent py-3 outline-none"
        />
      </div>
      <div class="mt-3 flex flex-wrap items-end gap-3">
        <label class="text-xs font-semibold"
          >Workflow<select
            aria-label="Workflow"
            bind:value={
              () => workflowKind,
              (value) => {
                workflowKind = value;
                remember();
              }
            }
            class="input mt-1 block"
            ><option value="">All workflows</option
            >{#each Object.entries(WORKFLOW_LABELS) as [value, label]}<option
                {value}>{label}</option
              >{/each}</select
          ></label
        >
        <label class="text-xs font-semibold"
          >Status<select
            aria-label="Status"
            bind:value={
              () => projectStatus,
              (value) => {
                projectStatus = value;
                remember();
              }
            }
            class="input mt-1 block"
            ><option value="">All statuses</option
            >{#each [...new Set(items.map( (item) => projectActivityStatus(item, appState.jobs) ))].sort() as status}<option
                value={status}>{status.replaceAll('_', ' ')}</option
              >{/each}</select
          ></label
        >
        <label class="text-xs font-semibold"
          >Sort<select
            aria-label="Sort"
            bind:value={
              () => sort,
              (value) => {
                sort = value;
                remember();
              }
            }
            class="input mt-1 block"
            >{#if currentFolder}<option value="manual">Course order</option
              >{/if}<option value="updated">Recently updated</option><option
              value="created">Recently created</option
            ><option value="name">Name</option>{#if hasSizes}<option
                value="size">Disk space</option
              >{/if}</select
          ></label
        >
        <p role="status" class="muted ml-auto py-2 text-xs">
          {loading
            ? 'Loading projects…'
            : `${groups.length} project${groups.length === 1 ? '' : 's'}`}
        </p>
      </div>
      {#if justTrashed}<div class="trashed" role="status">
          <Trash2 class="muted shrink-0" size={16} />
          <span class="min-w-0 flex-1 [overflow-wrap:anywhere]"
            >“{justTrashed.name}” is in the trash.</span
          >
          <button
            bind:this={undoButton}
            class="btn btn-secondary"
            onclick={() => restore(justTrashed!)}
            ><Undo2 size={15} />Undo</button
          >
          <button
            class="tool"
            aria-label="Close this message"
            onclick={() => (justTrashed = null)}><X size={15} /></button
          >
        </div>{/if}
      <div class="mt-5 space-y-3">
        {#each groups as group, index (group.id)}
          {@const nested = Boolean(group.membership)}
          {@const open =
            nested && (Boolean(variantsExpanded[group.id]) || filtersActive)}
          <article
            class="surface rounded-2xl border border-[var(--line)]"
            data-project-id={group.id}
          >
            <div class="flex flex-wrap items-start gap-3 p-4 sm:flex-nowrap">
              {#if nested}<button
                  class="mt-0.5 shrink-0 rounded-lg p-1"
                  aria-label={`${open ? 'Collapse' : 'Expand'} languages for ${group.name}`}
                  aria-expanded={open}
                  aria-controls={`project-languages-${group.id}`}
                  onclick={() => {
                    variantsExpanded[group.id] = !variantsExpanded[group.id];
                    remember();
                  }}
                  ><ChevronDown
                    size={18}
                    class={open ? '' : '-rotate-90'}
                  /></button
                >{/if}
              <div class="min-w-0 flex-1">
                <a
                  class="block break-words font-semibold"
                  href={projectHref(
                    group.sourceId,
                    selectedFolder === 'unfiled' ? '' : selectedFolder
                  )}>{group.name}</a
                >
                <p class="muted mt-1 text-xs">
                  {nested
                    ? `${languageLabel(group.source?.source_language || group.versions[0].source_language)} source · ${group.versions.length} language version${group.versions.length === 1 ? '' : 's'}`
                    : `${WORKFLOW_LABELS[group.versions[0].workflow_kind]} · ${projectActivity(group.versions[0], appState.jobs)} · Updated ${new Date(apiTimestamp(group.versions[0].updated_at)).toLocaleString()}`}{projectSize(
                    group
                  )
                    ? ` · ${formatBytes(projectSize(group))}`
                    : ''}
                </p>
                {#if nested}<p class="muted mt-2 text-xs">
                    {group.versions.map(versionLanguageLabel).join(' · ')}
                  </p>{:else}{@render trashedLine(group.versions[0])}{/if}
              </div>
              <div
                class="flex w-full flex-wrap items-center justify-end gap-1 sm:w-auto sm:shrink-0"
              >
                {#if currentFolder && sort === 'manual'}<button
                    class="tool"
                    aria-label={`Move ${group.name} up`}
                    disabled={ordering || index === 0}
                    onclick={() => move(group, -1)}
                    ><ArrowUp size={15} /></button
                  ><button
                    class="tool"
                    aria-label={`Move ${group.name} down`}
                    disabled={ordering || index === groups.length - 1}
                    onclick={() => move(group, 1)}
                    ><ArrowDown size={15} /></button
                  >{/if}
                <button
                  class="tool"
                  aria-label={`Folders for ${group.name}`}
                  title="Project folders"
                  onclick={() => (assignTarget = group)}
                  ><Folder size={16} /></button
                >
                {#if !nested}{@render itemActions(
                    group.versions[0],
                    false
                  )}{:else if group.source}<details class="relative">
                    <summary
                      class="tool list-none"
                      aria-label={`Project actions for ${group.name}`}
                      ><MoreHorizontal size={16} /></summary
                    >
                    <div
                      class="absolute right-0 z-20 mt-2 min-w-56 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3 shadow-lg"
                    >
                      <button
                        class="flex w-full items-center gap-2 rounded-lg p-2 text-left text-xs"
                        disabled={Boolean(checking)}
                        onclick={() => checkFiles(group.source!)}
                        ><RefreshCw size={15} />{checking === group.source.id
                          ? 'Checking the files…'
                          : 'Check shared files'}</button
                      >{#if group.source.trashed_at}<button
                          class="flex w-full items-center gap-2 rounded-lg p-2 text-left text-xs"
                          onclick={() => restore(group.source!)}
                          ><ArchiveRestore size={15} />Restore shared source</button
                        ><button
                          class="flex w-full items-center gap-2 rounded-lg p-2 text-left text-xs text-[var(--danger)]"
                          onclick={() => (deleteTarget = group.source!)}
                          ><Trash2 size={15} />{group.source.status ===
                          'purging'
                            ? 'Retry deletion'
                            : 'Delete permanently'}</button
                        >{:else}<button
                          class="flex w-full items-center gap-2 rounded-lg p-2 text-left text-xs text-[var(--danger)]"
                          onclick={() => trash(group.source!)}
                          ><Trash2 size={15} />Trash shared source</button
                        >
                        <p class="muted px-2 pt-1 text-xs">
                          Adding languages requires an available shared source.
                        </p>{/if}
                    </div>
                  </details>{/if}
              </div>
            </div>
            {#if nested}<div
                id={`project-languages-${group.id}`}
                hidden={!open}
                class="mx-4 mb-4 ml-7 border-l border-[var(--line)] pl-4"
              >
                <div
                  class="flex flex-wrap items-center gap-3 border-t border-[var(--line)] py-3"
                >
                  <FileCheck2 size={16} class="muted shrink-0" />
                  <div class="min-w-0 flex-1">
                    <p class="text-sm font-semibold">
                      Shared source · {languageLabel(
                        group.source?.source_language ||
                          group.versions[0].source_language
                      )}
                    </p>
                    <p class="muted mt-1 text-xs">
                      Source preparation, transcription and correction
                    </p>
                    {#if group.source?.trashed_at}<p
                        class="mt-1 text-xs text-[var(--danger)]"
                      >
                        Shared source is in Trash.
                      </p>{/if}
                  </div>
                  <a
                    class="text-xs font-semibold text-[var(--accent)]"
                    href={projectHref(
                      group.sourceId,
                      selectedFolder === 'unfiled' ? '' : selectedFolder,
                      '/sources'
                    )}>Review source</a
                  >
                </div>
                {#each group.versions as item (item.id)}<div
                    class="border-t border-[var(--line)] py-3"
                  >
                    <div class="flex flex-wrap items-center gap-3">
                      <a
                        href={projectHref(
                          item.id,
                          selectedFolder === 'unfiled' ? '' : selectedFolder
                        )}
                        class="min-w-0 flex-1 rounded-lg max-sm:basis-full"
                        class:language-match={filtersActive &&
                          matches(item, group.name)}
                        ><p class="text-sm font-semibold">
                          {versionLanguageLabel(
                            item
                          )}{#if !item.target_language}<span
                              class="muted font-normal"
                            >
                              · Original language</span
                            >{/if}
                        </p>
                        <p class="muted mt-1 text-xs">
                          {WORKFLOW_LABELS[item.workflow_kind]} · {projectActivity(
                            item,
                            appState.jobs
                          )}
                        </p>
                        {@render trashedLine(item)}</a
                      ><a
                        class="text-xs font-semibold text-[var(--accent)]"
                        href={projectHref(
                          item.id,
                          selectedFolder === 'unfiled' ? '' : selectedFolder
                        )}>Open language</a
                      >{@render itemActions(item, item.id === group.sourceId)}
                    </div>
                    {#if expanded === item.id}{@render artifactList(item)}{/if}
                  </div>{/each}
              </div>{:else if expanded === group.versions[0].id}{@render artifactList(
                group.versions[0]
              )}{/if}
          </article>
        {:else}{#if loading || !error}<div
              class="surface muted rounded-2xl p-8 text-center"
            >
              {#if loading}Loading projects…{:else if filtersActive && selectedFolder}
                <p>No project in this folder matches.</p>
                <button
                  class="btn btn-secondary mt-4"
                  onclick={() => void selectFolder('')}
                  >Look in all projects</button
                >
              {:else if filtersActive}
                <p>No project matches.</p>
                <button
                  class="btn btn-secondary mt-4"
                  onclick={() => {
                    search = workflowKind = projectStatus = '';
                    remember();
                  }}>Show all projects</button
                >
              {:else if selectedFolder === 'unfiled'}
                Every project is in a folder.
              {:else if selectedFolder}
                This folder is empty. Use a project’s folder button to add it
                here.
              {:else}
                <p>
                  There are no projects yet. Begin with a text, a recording or a
                  video.
                </p>
                <button
                  class="btn btn-primary mt-4"
                  onclick={() => (wizard = true)}
                  ><CirclePlus size={17} />Add your first project</button
                >
              {/if}
            </div>{/if}{/each}
      </div>
    </div>
  </div>
</div>

{#snippet checkedFiles(files: CheckedFile[], what: string)}
  {#if files.length}
    <p>{files.length} {files.length === 1 ? 'file is' : 'files are'} {what}</p>
    <ul class="muted my-2 list-disc pl-5 text-xs">
      {#each files.slice(0, 20) as file (file.artifact_id)}<li
          class="break-all"
        >
          {file.name ?? file.artifact_id}
        </li>{/each}
      {#if files.length > 20}<li>and {files.length - 20} more</li>{/if}
    </ul>
  {/if}
{/snippet}

{#snippet trashedLine(item: SessionRecord)}
  {#if item.trashed_at}<p class="muted mt-1 text-xs">
      {item.status === 'purging'
        ? 'Permanent deletion in progress or awaiting retry'
        : retentionEnabled && item.purge_after
          ? `Scheduled for deletion ${new Date(apiTimestamp(item.purge_after)).toLocaleString()}`
          : 'Kept in Trash'}
    </p>{/if}
{/snippet}

{#snippet itemActions(item: SessionRecord, sharedOwner: boolean)}
  <button
    onclick={() => checkFiles(item)}
    disabled={Boolean(checking)}
    aria-busy={checking === item.id}
    title="Check files"
    aria-label={`Check the files of ${item.name}`}
    class="tool"
    ><RefreshCw
      size={16}
      class={checking === item.id ? 'animate-spin' : ''}
    /></button
  >
  {#if !sharedOwner}
    {#if item.status === 'trashed' || item.status === 'purging'}{#if item.status !== 'purging'}<button
          onclick={() => restore(item)}
          class="tool"><ArchiveRestore size={16} />Restore</button
        >{/if}<button
        class="tool text-[var(--danger)]"
        onclick={() => (deleteTarget = item)}
        ><Trash2 size={16} />{item.status === 'purging'
          ? 'Retry deletion'
          : 'Delete permanently'}</button
      >{:else}<button
        onclick={() => trash(item)}
        class="tool text-[var(--danger)]"><Trash2 size={16} />Trash</button
      >{/if}
  {/if}
  <button
    onclick={() => expand(item.id)}
    class="tool"
    aria-label={`${expanded === item.id ? 'Collapse' : 'Expand'} artifacts for ${item.name}`}
    aria-expanded={expanded === item.id}
    ><ChevronDown
      class={expanded === item.id ? 'rotate-180' : ''}
      size={17}
    /></button
  >
{/snippet}

{#snippet artifactList(item: SessionRecord)}
  {@const shown = files[item.id]}
  <div class="mt-3 border-t border-[var(--line)] bg-[var(--paper)] p-3">
    <div class="mb-4">
      <ProjectSpace
        sessionId={item.id}
        onchange={(bytes) => {
          sizes[item.id] = bytes;
          void loadFiles(item.id);
        }}
      />
    </div>
    <div class="section-label mb-3">Artifacts</div>
    <div class="grid gap-2 md:grid-cols-2">
      {#each shown?.items ?? [] as artifact (artifact.id)}<button
          onclick={() => (preview = artifact)}
          class="flex min-w-0 items-center gap-3 rounded-xl border border-[var(--line)] p-3 text-left"
          >{#if artifact.kind === 'audio'}<FileAudio
              size={17}
              class="shrink-0"
            />{:else}<FileText size={17} class="shrink-0" />{/if}
          <div class="min-w-0">
            <div class="truncate text-sm font-semibold">
              {artifactRoleLabel(artifact.role)}
            </div>
            <div class="muted truncate text-xs">
              {artifact.relative_path} · {artifact.state}
            </div>
          </div></button
        >{:else}{#if shown && !shown.recordings}<p class="muted text-sm">
            No registered artifacts.
          </p>{/if}{/each}
    </div>
    {#if filesLoading === item.id && !shown}<p
        class="muted text-sm"
        role="status"
      >
        Loading the files of this project…
      </p>{/if}
    {#if filesError}<div
        class="mt-3 flex flex-wrap items-center gap-3 text-sm"
        role="alert"
      >
        <span class="text-[var(--danger)]">{filesError}</span><button
          class="btn"
          onclick={() => loadFiles(item.id)}>Try again</button
        >
      </div>{/if}
    {#if shown?.recordings}<p class="muted mt-3 text-sm">
        {shown.recordings === 1
          ? 'One recording of a single passage is'
          : `${shown.recordings.toLocaleString()} recordings of single passages are`}
        not listed here.
        <a class="underline" href={`/sessions/${item.id}/generation`}
          >Open Generation</a
        >
      </p>{/if}
    {#if shown && shown.items.length < shown.total}<button
        class="btn btn-secondary mt-3"
        disabled={filesLoading === item.id}
        onclick={() => loadFiles(item.id, true)}
        >Load more ({shown.items.length} of {shown.total.toLocaleString()})</button
      >{/if}
  </div>
{/snippet}

{#if preview}<ArtifactPreview
    artifact={preview}
    onclose={() => (preview = null)}
  />{/if}
{#if wizard}<NewSessionWizard
    initialFolder={currentFolder}
    onclose={() => (wizard = false)}
  />{/if}
{#if deleteTarget}<SessionDeleteDialog
    session={deleteTarget}
    onclose={() => (deleteTarget = null)}
    ondeleted={async () => {
      if (justTrashed?.id === deleteTarget?.id) justTrashed = null;
      await load();
      await appState.refresh();
    }}
  />{/if}
{#if folderDialog}<ProjectFolderDialog
    store={folders}
    folder={editFolder}
    parentId={currentFolder?.id ?? null}
    onclose={() => (folderDialog = false)}
    onsaved={(id) => void selectFolder(id ?? '')}
  />{/if}
{#if assignTarget}<ProjectFolderAssignment
    store={folders}
    projectId={assignTarget.id}
    projectName={assignTarget.name}
    onclose={() => (assignTarget = null)}
  />{/if}

<style>
  .tool {
    display: flex;
    align-items: center;
    gap: 0.4rem;
    border: 1px solid var(--line);
    border-radius: 0.7rem;
    padding: 0.55rem 0.6rem;
    font-size: 0.8125rem;
    font-weight: 600;
  }
  .trashed {
    position: sticky;
    /* Below the bar that a narrow window has at the top. */
    top: 4.75rem;
    z-index: 10;
    display: flex;
    align-items: center;
    gap: 0.75rem;
    margin-top: 1.25rem;
    border: 1px solid var(--line);
    border-radius: 0.9rem;
    background: var(--paper-strong);
    box-shadow: var(--shadow);
    padding: 0.6rem 0.75rem 0.6rem 1rem;
    font-size: 0.875rem;
  }
  @media (min-width: 768px) {
    .trashed {
      top: 0.75rem;
    }
  }
  .language-match {
    background: var(--accent-soft);
    padding: 0.4rem 0.5rem;
  }
</style>
