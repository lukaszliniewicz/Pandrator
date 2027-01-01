<script lang="ts">
  import { apiTimestamp } from '$lib/run-metrics';
  import { errorMessage } from '$lib/errors';
  import {
    Check,
    CircleAlert,
    Languages,
    Pencil,
    Plus,
    Search,
    Sparkles,
    Trash2,
    X
  } from '@lucide/svelte';
  import { onMount, untrack } from 'svelte';
  import { pronunciationApi } from '$lib/admin-api';
  import { appState } from '$lib/app-state.svelte';
  import type { SessionRecord } from '$lib/api-models';
  import { modalFocus } from '$lib/modal-focus';
  import { sessionApi } from '$lib/domain-api';

  type Pronunciation = {
    id: string;
    scope: 'global' | 'session';
    session_id: string | null;
    session_name: string | null;
    source_form: string;
    language: string;
    phonetic: string;
    backend: string;
    status: 'proposed' | 'reviewed' | 'disabled';
    source: string;
    notes: string | null;
    metadata: Record<string, unknown>;
    revision: number;
    updated_at: string;
  };

  type Counts = Record<Pronunciation['status'] | 'global', number>;

  type FormState = {
    source_form: string;
    phonetic: string;
    language: string;
    backend: string;
    scope: 'global' | 'session';
    session_id: string;
    status: 'proposed' | 'reviewed' | 'disabled';
    notes: string;
  };

  const blankForm = (): FormState => ({
    source_form: '',
    phonetic: '',
    language: 'und',
    backend: '*',
    scope: 'global',
    session_id: '',
    status: 'reviewed',
    notes: ''
  });

  const workspaceId = untrack(() =>
    appState.collaborationEnabled
      ? appState.activeWorkspaceId || undefined
      : undefined
  );
  const workspaceName = $derived.by(() => {
    if (!appState.collaborationEnabled) return undefined;
    return appState.activeWorkspace?.kind === 'personal'
      ? 'My workspace'
      : appState.activeWorkspace?.name;
  });
  let canEdit = $state(true);
  let items = $state<Pronunciation[]>([]);
  let counts = $state<Counts | null>(null);
  let nextCursor = $state<string | null>(null);
  let loadingMore = $state(false);
  let asked = { query: '', status: '', scope: '', language: '' };
  let sessions = $state<SessionRecord[]>([]);
  let loading = $state(true);
  let saving = $state(false);
  let error = $state('');
  let saveError = $state('');
  let query = $state('');
  let status = $state('');
  let scope = $state('');
  let language = $state('');
  let editorOpen = $state(false);
  let editing = $state<Pronunciation | null>(null);
  let form = $state<FormState>(blankForm());

  function rendered(phonetic: string) {
    return phonetic.replaceAll('-', '');
  }

  function dateLabel(value: string) {
    return new Intl.DateTimeFormat(undefined, { dateStyle: 'medium' }).format(
      new Date(apiTimestamp(value))
    );
  }

  const PAGE_SIZE = 100;
  /** Only the newest reading of the list is taken. */
  let request = 0;
  /** Rows changed here, which an answer on its way does not know of. */
  let changes = 0;

  function listQuery(cursor?: string) {
    const parameters = new URLSearchParams({ limit: String(PAGE_SIZE) });
    if (cursor) parameters.set('cursor', cursor);
    if (asked.query) parameters.set('q', asked.query);
    if (asked.status) parameters.set('status', asked.status);
    if (asked.scope) parameters.set('scope', asked.scope);
    if (asked.language) parameters.set('language', asked.language);
    if (workspaceId) parameters.set('workspace_id', workspaceId);
    return parameters;
  }

  async function load() {
    const serial = ++request;
    // What "Show more" asks for later belongs to this same list.
    asked = {
      query: query.trim(),
      status,
      scope,
      language: language.trim()
    };
    loading = true;
    loadingMore = false;
    error = '';
    try {
      const result = await pronunciationApi.list<Pronunciation>(listQuery());
      if (serial !== request) return;
      items = result.items;
      counts = result.counts;
      nextCursor = result.next_cursor;
      canEdit = result.can_edit;
    } catch (caught) {
      if (serial !== request) return;
      error = errorMessage(caught);
      // The place kept belongs to the list that was asked for before.
      nextCursor = null;
    } finally {
      if (serial === request) loading = false;
    }
  }

  async function showMore() {
    if (!nextCursor || loadingMore) return;
    const serial = request;
    const before = changes;
    loadingMore = true;
    error = '';
    try {
      const result = await pronunciationApi.list<Pronunciation>(
        listQuery(nextCursor)
      );
      if (serial !== request) return;
      // An entry approved after it was shown can come again.
      const shown = new Set(items.map((item) => item.id));
      items = [...items, ...result.items.filter((item) => !shown.has(item.id))];
      if (before === changes) counts = result.counts;
      nextCursor = result.next_cursor;
    } catch (caught) {
      if (serial === request) error = errorMessage(caught);
    } finally {
      if (serial === request) loadingMore = false;
    }
  }

  function count(item: Pronunciation, by: number) {
    changes += 1;
    if (!counts) return;
    counts[item.status] += by;
    if (item.scope === 'global') counts.global += by;
  }

  /** Change the row from the answer, so that the list keeps its place. */
  function replaceRow(updated: Pronunciation) {
    const at = items.findIndex((item) => item.id === updated.id);
    if (at < 0) return;
    const before = items[at];
    const session_name =
      updated.session_name ??
      (updated.session_id === before.session_id
        ? before.session_name
        : (sessions.find((item) => item.id === updated.session_id)?.name ??
          null));
    count(before, -1);
    items[at] = { ...updated, session_name };
    count(items[at], 1);
  }

  function mayLeave(before: Pronunciation, after: Pronunciation) {
    const differs = (...keys: (keyof Pronunciation)[]) =>
      keys.some((key) => before[key] !== after[key]);
    return Boolean(
      (asked.language && differs('language')) ||
      (asked.scope && differs('scope')) ||
      (asked.status && differs('status')) ||
      (asked.query && differs('source_form', 'phonetic', 'notes'))
    );
  }

  function createEntry() {
    editing = null;
    form = blankForm();
    saveError = '';
    editorOpen = true;
  }

  function editEntry(item: Pronunciation) {
    editing = item;
    form = {
      source_form: item.source_form,
      phonetic: item.phonetic,
      language: item.language,
      backend: item.backend,
      scope: item.scope,
      session_id: item.session_id ?? '',
      status: item.status,
      notes: item.notes ?? ''
    };
    saveError = '';
    editorOpen = true;
  }

  async function save() {
    if (!form.source_form.trim() || !form.phonetic.trim()) return;
    saving = true;
    saveError = '';
    // Another entry may be open by the time the answer comes.
    const submitted = form;
    const payload = {
      ...form,
      source_form: form.source_form.trim(),
      phonetic: form.phonetic.trim(),
      language: form.language.trim() || 'und',
      backend: form.backend.trim() || '*',
      session_id: form.scope === 'session' ? form.session_id || null : null,
      notes: form.notes.trim() || null,
      workspace_id: workspaceId ?? null
    };
    try {
      if (editing) {
        const before = editing;
        const updated = await pronunciationApi.update<Pronunciation>(
          before.id,
          before.revision,
          payload
        );
        if (form === submitted) editorOpen = false;
        // The list is filtered by what was changed: the row may not belong.
        if (mayLeave(before, updated)) await load();
        else replaceRow(updated);
      } else {
        await pronunciationApi.create<Pronunciation>(payload);
        if (form === submitted) editorOpen = false;
        await load();
      }
    } catch (caught) {
      if (form === submitted) saveError = errorMessage(caught);
    } finally {
      saving = false;
    }
  }

  async function setStatus(item: Pronunciation, next: Pronunciation['status']) {
    error = '';
    try {
      replaceRow(
        await pronunciationApi.update<Pronunciation>(item.id, item.revision, {
          status: next,
          workspace_id: workspaceId ?? null
        })
      );
    } catch (caught) {
      error = errorMessage(caught);
    }
  }

  async function remove(item: Pronunciation) {
    if (!confirm(`Delete the pronunciation for “${item.source_form}”?`)) return;
    error = '';
    try {
      await pronunciationApi.remove(item.id, item.revision, workspaceId);
      const at = items.findIndex((entry) => entry.id === item.id);
      if (at >= 0) count(items.splice(at, 1)[0], -1);
    } catch (caught) {
      error = errorMessage(caught);
    }
  }

  onMount(() => {
    // The list does not wait for the names of the projects.
    void sessionApi
      .list(false, workspaceId)
      .then((result) => (sessions = result.items))
      .catch(() => {});
    void load();
  });
</script>

<div class="mx-auto max-w-[92rem]">
  <header class="flex flex-wrap items-end justify-between gap-5">
    <div class="max-w-3xl">
      <h1 class="mt-2 text-3xl font-semibold tracking-tight sm:text-4xl">
        Pronunciation library
      </h1>
      <p class="muted mt-3 max-w-2xl leading-relaxed">
        Reviewed entries are deterministic, speech-only respellings. Pandrator
        uses them only when <strong class="text-[var(--ink)]"
          >Apply reviewed pronunciation-library overrides</strong
        > is enabled in Text settings and the entry matches the project, language,
        and TTS backend. Display and source text stay unchanged. Hyphens make syllables
        readable here; the speech renderer removes them deterministically.
      </p>
      <p class="muted mt-3 max-w-2xl text-sm leading-relaxed">
        Use <span class="font-semibold text-[var(--ink)]">Reviewed</span> for
        entries that are ready to send to TTS;
        <span class="font-semibold text-[var(--ink)]">Needs review</span>
        and <span class="font-semibold text-[var(--ink)]">Disabled</span>
        entries are not applied. After changing an entry or the setting, regenerate
        the affected audio.
      </p>
      {#if workspaceName}
        <p class="mt-3 max-w-2xl text-sm leading-relaxed">
          These entries belong to <strong>{workspaceName}</strong> and apply to
          its projects only.{canEdit
            ? ''
            : ' You can read them, but not change them.'}
        </p>
      {/if}
    </div>
    {#if canEdit}
      <button onclick={createEntry} class="btn btn-primary"
        ><Plus size={17} /> Add pronunciation</button
      >
    {/if}
  </header>

  <section class="mt-7 grid gap-3 sm:grid-cols-3">
    <div class="metric-card">
      <span>Needs review</span><strong>{counts?.proposed ?? 0}</strong><small
        >Model suggestions remain inactive</small
      >
    </div>
    <div class="metric-card">
      <span>Ready to reuse</span><strong>{counts?.reviewed ?? 0}</strong><small
        >Reviewed entries only</small
      >
    </div>
    <div class="metric-card">
      <span>Available everywhere</span><strong>{counts?.global ?? 0}</strong
      ><small>Global scope</small>
    </div>
  </section>

  <section class="surface mt-5 overflow-hidden rounded-3xl">
    <form
      class="grid gap-3 border-b border-[var(--line)] p-4 lg:grid-cols-[minmax(12rem,1fr)_8.5rem_8.5rem_7.5rem_6.5rem]"
      onsubmit={(event) => {
        event.preventDefault();
        load();
      }}
    >
      <label class="search-field"
        ><Search size={16} /><input
          bind:value={query}
          aria-label="Search pronunciations"
          placeholder="Search written or phonetic form"
        /></label
      >
      <select class="input" bind:value={status} aria-label="Status filter"
        ><option value="">All statuses</option><option value="proposed"
          >Needs review</option
        ><option value="reviewed">Reviewed</option><option value="disabled"
          >Disabled</option
        ></select
      >
      <select class="input" bind:value={scope} aria-label="Scope filter"
        ><option value="">All scopes</option><option value="global"
          >Global</option
        ><option value="session">Project</option></select
      >
      <input
        class="input"
        bind:value={language}
        placeholder="Language, e.g. en"
        aria-label="Language filter"
      />
      <button class="btn btn-secondary"><Search size={15} /> Filter</button>
    </form>

    {#if error}
      <div
        class="flex items-start gap-2 border-b border-[var(--danger)]/40 bg-[var(--danger-soft)] px-5 py-3 text-sm text-[var(--danger)]"
      >
        <CircleAlert class="mt-0.5 shrink-0" size={16} />{error}
      </div>
    {/if}

    {#if loading}
      <div class="grid min-h-64 place-items-center">
        <span class="section-label">Loading pronunciations…</span>
      </div>
    {:else if !items.length && !nextCursor}
      <div class="grid min-h-72 place-items-center px-6 text-center">
        <div>
          <Languages class="mx-auto text-[var(--accent)]" size={34} />
          <h2 class="mt-4 text-xl font-semibold">No matching pronunciations</h2>
          <p class="muted mt-2 text-sm">
            Add one manually, or let speech planning propose entries for review.
          </p>
        </div>
      </div>
    {:else}
      <div class="divide-y divide-[var(--line)]">
        {#each items as item (item.id)}
          <article
            class:inactive={item.status === 'disabled'}
            class="entry-row grid gap-4 px-5 py-4 lg:grid-cols-[minmax(12rem,1fr)_minmax(14rem,1.2fr)_minmax(12rem,.8fr)_auto] lg:items-center"
          >
            <div class="min-w-0">
              <div class="flex flex-wrap items-center gap-2">
                <strong class="truncate text-base">{item.source_form}</strong
                ><span class={`state ${item.status}`}
                  >{item.status === 'proposed'
                    ? 'needs review'
                    : item.status}</span
                >
              </div>
              <div class="muted mt-1 flex flex-wrap gap-x-2 text-xs">
                <span>{item.language}</span><span>·</span><span
                  >{item.backend === '*'
                    ? 'Any TTS backend'
                    : item.backend}</span
                ><span>·</span><span>{dateLabel(item.updated_at)}</span>
              </div>
            </div>
            <div>
              <div
                class="font-mono text-sm font-semibold tracking-wide text-[var(--accent)]"
              >
                {item.phonetic}
              </div>
              <div class="muted mt-1 text-xs">
                Sent as <span class="font-mono text-[var(--ink)]"
                  >{rendered(item.phonetic)}</span
                >
              </div>
            </div>
            <div class="min-w-0 text-xs">
              <div class="font-semibold">
                {item.scope === 'global'
                  ? 'Global library'
                  : item.session_name || 'Project override'}
              </div>
              {#if item.notes}<p class="muted mt-1 line-clamp-2">
                  {item.notes}
                </p>{:else if item.source === 'speech_plan'}<p
                  class="muted mt-1"
                >
                  Suggested by a validated speech plan.
                </p>{/if}
            </div>
            {#if canEdit}
              <div class="flex flex-wrap justify-end gap-2">
                {#if item.status === 'proposed'}<button
                    onclick={() => setStatus(item, 'reviewed')}
                    class="btn btn-sm btn-primary"
                    ><Check size={14} /> Approve</button
                  >{/if}
                {#if item.status === 'reviewed'}<button
                    onclick={() => setStatus(item, 'disabled')}
                    class="btn btn-sm btn-secondary">Disable</button
                  >{:else if item.status === 'disabled'}<button
                    onclick={() => setStatus(item, 'reviewed')}
                    class="btn btn-sm btn-secondary">Enable</button
                  >{/if}
                <button
                  onclick={() => editEntry(item)}
                  class="btn btn-sm btn-secondary"
                  aria-label={`Edit ${item.source_form}`}
                  ><Pencil size={14} /></button
                >
                <button
                  onclick={() => remove(item)}
                  class="btn btn-sm btn-secondary danger"
                  aria-label={`Delete ${item.source_form}`}
                  ><Trash2 size={14} /></button
                >
              </div>
            {/if}
          </article>
        {/each}
      </div>
      {#if nextCursor}<div
          class="flex justify-center border-t border-[var(--line)] p-4"
        >
          <button
            class="btn btn-secondary"
            disabled={loadingMore}
            onclick={() => void showMore()}>Show more</button
          >
        </div>{/if}
    {/if}
  </section>
</div>

{#if editorOpen}
  <div
    class="fixed inset-0 z-[100] grid place-items-center bg-black/55 p-3 backdrop-blur-sm"
    role="presentation"
    onclick={(event) =>
      event.target === event.currentTarget && (editorOpen = false)}
  >
    <div
      use:modalFocus={{ onclose: () => (editorOpen = false) }}
      class="surface modal-panel flex w-full max-w-2xl flex-col"
      role="dialog"
      aria-modal="true"
      aria-labelledby="pronunciation-editor-title"
    >
      <form
        class="flex min-h-0 flex-1 flex-col"
        onsubmit={(event) => {
          event.preventDefault();
          save();
        }}
      >
        <header
          class="flex items-start gap-4 border-b border-[var(--line)] px-6 py-5"
        >
          <div class="min-w-0 flex-1">
            <h2
              id="pronunciation-editor-title"
              class="mt-1 text-2xl font-semibold"
            >
              {editing ? editing.source_form : 'Add a pronunciation'}
            </h2>
          </div>
          <button
            type="button"
            onclick={() => (editorOpen = false)}
            class="btn btn-icon btn-quiet"
            aria-label="Close"><X size={20} /></button
          >
        </header>
        <div class="modal-scroll grid gap-5 p-6 sm:grid-cols-2">
          <label class="field sm:col-span-2"
            ><span>Written form</span><input
              class="input"
              bind:value={form.source_form}
              required
              placeholder="Imaoka"
            /></label
          >
          <label class="field sm:col-span-2"
            ><span>Structured pronunciation</span><input
              class="input"
              bind:value={form.phonetic}
              required
              placeholder="ee-mah-oh-kah or łys-kon-syn"
            /><small
              >Lowercase Unicode letters; use internal hyphens for syllables and
              spaces between words.</small
            ></label
          >
          <div class="preview sm:col-span-2">
            <Sparkles size={16} /><span
              ><strong>TTS rendering:</strong>
              {form.phonetic ? rendered(form.phonetic) : '—'}</span
            >
          </div>
          <label class="field"
            ><span>Language</span><input
              class="input"
              bind:value={form.language}
              placeholder="und"
            /></label
          >
          <label class="field"
            ><span>TTS backend</span><input
              class="input"
              bind:value={form.backend}
              placeholder="*"
            /><small>Use * for every backend.</small></label
          >
          <label class="field"
            ><span>Scope</span><select class="input" bind:value={form.scope}
              ><option value="global">Global</option><option value="session"
                >One project</option
              ></select
            ></label
          >
          {#if form.scope === 'session'}<label class="field"
              ><span>Project</span><select
                class="input"
                bind:value={form.session_id}
                required
                ><option value="">Choose a project</option
                >{#each sessions as session}<option value={session.id}
                    >{session.name}</option
                  >{/each}</select
              ></label
            >{/if}
          <label class="field"
            ><span>Status</span><select class="input" bind:value={form.status}
              ><option value="reviewed">Reviewed</option><option
                value="proposed">Needs review</option
              ><option value="disabled">Disabled</option></select
            ></label
          >
          <label class="field sm:col-span-2"
            ><span>Notes</span><textarea
              class="input"
              bind:value={form.notes}
              rows="3"
              placeholder="Language, source, or voice-specific guidance"
            ></textarea></label
          >
        </div>
        <footer
          class="flex flex-wrap items-center justify-end gap-3 border-t border-[var(--line)] px-6 py-4"
        >
          {#if saveError}<p
              role="alert"
              class="flex min-w-0 flex-1 items-start gap-2 text-sm text-[var(--danger)]"
            >
              <CircleAlert class="mt-0.5 shrink-0" size={16} />{saveError}
            </p>{/if}
          <button
            type="button"
            onclick={() => (editorOpen = false)}
            class="btn btn-secondary">Cancel</button
          ><button
            disabled={saving ||
              !form.source_form.trim() ||
              !form.phonetic.trim()}
            class="btn btn-primary"
            ><Check size={16} />{saving
              ? 'Saving…'
              : 'Save pronunciation'}</button
          >
        </footer>
      </form>
    </div>
  </div>
{/if}

<style>
  .metric-card {
    display: grid;
    grid-template-columns: 1fr auto;
    gap: 0.15rem 0.8rem;
    border: 1px solid var(--line);
    border-radius: 1.15rem;
    background: color-mix(in srgb, var(--paper-strong) 92%, transparent);
    padding: 1rem 1.1rem;
  }
  .metric-card span {
    font-size: 0.8125rem;
    font-weight: 750;
    color: var(--muted);
  }
  .metric-card strong {
    grid-row: span 2;
    font-size: 1.8rem;
    line-height: 1;
    color: var(--accent);
  }
  .metric-card small {
    font-size: 0.8125rem;
    color: var(--muted);
  }
  .search-field {
    display: flex;
    align-items: center;
    gap: 0.55rem;
    border: 1px solid var(--field-line);
    border-radius: 0.5rem;
    background: var(--paper-strong);
    padding: 0 0.75rem;
  }
  .search-field:focus-within {
    border-color: var(--accent);
    outline: 2px solid var(--accent);
    outline-offset: 1px;
  }
  .search-field input {
    width: 100%;
    min-width: 0;
    min-height: 2.6rem;
    border: 0;
    background: transparent;
    outline: 0;
  }
  .entry-row.inactive {
    opacity: 0.56;
  }
  .state {
    border-radius: 999px;
    padding: 0.2rem 0.48rem;
    font-size: 0.8125rem;
    font-weight: 800;
  }
  .state.proposed {
    background: rgba(245, 158, 11, 0.15);
    color: var(--warning);
  }
  .state.reviewed {
    background: color-mix(in srgb, var(--success) 15%, transparent);
    color: var(--success);
  }
  .state.disabled {
    background: var(--accent-soft);
    color: var(--muted);
  }
  .danger:hover {
    border-color: rgba(239, 68, 68, 0.35);
    color: var(--danger);
  }
  .field {
    display: flex;
    flex-direction: column;
    gap: 0.45rem;
  }
  .field > span {
    font-size: 0.8125rem;
    font-weight: 750;
  }
  .field small {
    color: var(--muted);
    font-size: 0.8125rem;
  }
  .preview {
    display: flex;
    align-items: center;
    gap: 0.55rem;
    border: 1px solid color-mix(in srgb, var(--accent) 30%, var(--line));
    border-radius: 0.9rem;
    background: var(--accent-soft);
    padding: 0.8rem 1rem;
    color: var(--accent);
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 0.8125rem;
  }
</style>
