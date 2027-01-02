<script lang="ts">
  import { apiTimestamp } from '$lib/run-metrics';
  import { onMount, tick } from 'svelte';
  import { page } from '$app/state';
  import { goto } from '$app/navigation';
  import { ApiError, ApiMutationAttempt, createId, apiJson } from '$lib/api';
  import {
    publicLinkApi,
    type PublicReview,
    type VisitorSubmissionDetail
  } from '$lib/public-link-api';
  import {
    activeProjectLink,
    clearProjectLink,
    projectLinkUrl,
    selectProjectLink
  } from '$lib/project-link-context';
  import { guardEditorNavigation } from '$lib/editor-navigation';
  import ChoiceDialog from '$lib/ChoiceDialog.svelte';
  import UnsavedChangesDialog from '$lib/UnsavedChangesDialog.svelte';
  import { errorMessage } from '$lib/errors';

  type DraftChange = { segment_id: string; text: string };
  type StoredDraft = {
    link_id: string;
    target_artifact_id: string;
    expected_source_hash: string;
    reviewer_label: string;
    changes: DraftChange[];
    submission_key: string;
    submission_signature: string;
  };
  const staleWarning =
    'Somebody has changed this translation since your link was made. Send your corrections all the same: the project editor sees both texts where they differ.';

  let preview = $state<PublicReview>();
  // The file it began with, so that turning a page does not stop the video.
  let video = $state<PublicReview['video']>(null);
  let videoError = $state('');
  let player = $state<HTMLVideoElement>();
  let drafts = $state<Record<string, string>>({});
  let originals = $state<Record<string, string>>({});
  let reviewer = $state('');
  let offset = $state(0);
  let loading = $state(true);
  let saving = $state(false);
  let error = $state('');
  let notice = $state('');
  let submitted = $state(false);
  let sessionEnded = $state(false);
  let renewalLink = $state('');
  let pendingLeave = $state<(() => void) | null>(null);
  let pendingImport = $state<{ draft: StoredDraft; clashes: number } | null>(
    null
  );
  let latestSubmission = $state<VisitorSubmissionDetail>();
  let submissionKey = $state(createId());
  let submissionSignature = $state('');
  let importing = $state(false);
  let importVersion = 0;
  let passages = $state<HTMLElement>();
  const range = $derived.by(() => {
    if (!preview?.items.length) return `${preview?.total ?? 0} passages`;
    const first = preview.items[0].ordinal + 1;
    const last = preview.items.at(-1)!.ordinal + 1;
    return `Passages ${first} to ${last} of ${preview.total}`;
  });
  let draftInitialized = false;
  let attempt = new ApiMutationAttempt();
  const changes = $derived(
    Object.entries(drafts)
      .filter(([id, text]) => text !== originals[id])
      .map(([segment_id, text]) => ({ segment_id, text }))
  );

  function signatureFor(
    pending: DraftChange[],
    reviewerLabel: string,
    expectedSourceHash: string
  ) {
    const ordered = [...pending].sort((left, right) =>
      left.segment_id < right.segment_id
        ? -1
        : left.segment_id > right.segment_id
          ? 1
          : 0
    );
    return JSON.stringify({
      expected_source_hash: expectedSourceHash,
      changes: ordered,
      reviewer_label: reviewerLabel.trim() || null
    });
  }
  function draftStorageKey(linkId: string, artifactId: string) {
    return `pandrator-review-draft:${linkId}:${artifactId}`;
  }
  function parseDraft(raw: unknown): StoredDraft {
    const message = 'This file is not a valid translation review draft.';
    if (!raw || typeof raw !== 'object' || Array.isArray(raw))
      throw new Error(message);
    const value = raw as Record<string, unknown>;
    if (
      typeof value.link_id !== 'string' ||
      !value.link_id ||
      typeof value.target_artifact_id !== 'string' ||
      !value.target_artifact_id ||
      typeof value.expected_source_hash !== 'string' ||
      !value.expected_source_hash ||
      (value.reviewer_label !== null &&
        typeof value.reviewer_label !== 'string') ||
      (typeof value.reviewer_label === 'string' &&
        value.reviewer_label.length > 80) ||
      typeof value.submission_key !== 'string' ||
      !value.submission_key ||
      value.submission_key.length > 100 ||
      (value.submission_signature !== undefined &&
        typeof value.submission_signature !== 'string') ||
      !Array.isArray(value.changes)
    )
      throw new Error(message);
    const seen = new Set<string>();
    const changes: DraftChange[] = [];
    for (const change of value.changes) {
      if (!change || typeof change !== 'object' || Array.isArray(change))
        throw new Error(message);
      const item = change as Record<string, unknown>;
      if (
        typeof item.segment_id !== 'string' ||
        !item.segment_id ||
        typeof item.text !== 'string' ||
        item.text.length > 20000 ||
        seen.has(item.segment_id)
      )
        throw new Error(message);
      seen.add(item.segment_id);
      changes.push({ segment_id: item.segment_id, text: item.text });
    }
    return {
      link_id: value.link_id,
      target_artifact_id: value.target_artifact_id,
      expected_source_hash: value.expected_source_hash,
      reviewer_label:
        typeof value.reviewer_label === 'string' ? value.reviewer_label : '',
      changes,
      submission_key: value.submission_key,
      submission_signature:
        typeof value.submission_signature === 'string'
          ? value.submission_signature
          : ''
    };
  }
  function readStoredDraft(
    linkId: string,
    targetArtifactId: string
  ): StoredDraft | null {
    try {
      if (typeof localStorage === 'undefined') return null;
      const raw = localStorage.getItem(
        draftStorageKey(linkId, targetArtifactId)
      );
      if (!raw) return null;
      const draft = parseDraft(JSON.parse(raw));
      if (
        draft.link_id !== linkId ||
        draft.target_artifact_id !== targetArtifactId ||
        draft.changes.length === 0
      )
        return null;
      return draft;
    } catch {
      return null;
    }
  }
  function removeStoredDraft(linkId: string, targetArtifactId: string) {
    try {
      if (typeof localStorage === 'undefined') return;
      localStorage.removeItem(draftStorageKey(linkId, targetArtifactId));
    } catch {
      /* Storage is unavailable. */
    }
  }
  function applyDraft(draft: StoredDraft) {
    const next: Record<string, string> = {};
    for (const [id, text] of Object.entries(originals)) next[id] = text;
    for (const change of draft.changes) next[change.segment_id] = change.text;
    drafts = next;
    reviewer = draft.reviewer_label;
    const expected = preview?.target_hash ?? draft.expected_source_hash;
    const signature = signatureFor(
      draft.changes,
      draft.reviewer_label,
      expected
    );
    if (
      draft.expected_source_hash === expected &&
      draft.submission_signature === signature
    ) {
      submissionKey = draft.submission_key;
    } else {
      submissionKey = createId();
    }
    submissionSignature = signature;
  }
  function requestLeave(action: () => void) {
    if (saving) return;
    if (changes.length) pendingLeave = action;
    else action();
  }
  function failed(caught: unknown) {
    error = errorMessage(caught);
    if (
      caught instanceof ApiError &&
      (caught.status === 401 || caught.code === 'csrf_failed')
    )
      sessionEnded = true;
  }
  async function renew() {
    saving = true;
    try {
      const url = new URL(renewalLink.trim());
      if (
        url.origin !== location.origin ||
        url.pathname !== `/share/${page.params.id}`
      )
        throw new Error('Use the original link for this review.');
      const token = new URLSearchParams(url.hash.slice(1)).get('token');
      if (!token)
        throw new Error(
          'Paste the complete review link, including its fragment.'
        );
      const result = await publicLinkApi.redeem(page.params.id!, token);
      selectProjectLink({
        id: result.link.id,
        csrf: result.csrf_token,
        mode: result.link.mode,
        projectId: result.link.project_id,
        rootSessionId: result.link.root_session_id,
        label: result.link.label
      });
      sessionEnded = false;
      renewalLink = '';
      error = '';
      notice = 'Visitor access renewed. Your draft is preserved.';
    } catch (caught) {
      failed(caught);
    } finally {
      saving = false;
    }
  }
  function downloadDraft() {
    if (!preview) return;
    const draft: StoredDraft = {
      link_id: page.params.id!,
      target_artifact_id: preview.target_artifact_id,
      expected_source_hash: preview.target_hash,
      reviewer_label: reviewer,
      changes,
      submission_key: submissionKey,
      submission_signature: signatureFor(changes, reviewer, preview.target_hash)
    };
    const url = URL.createObjectURL(
      new Blob([JSON.stringify(draft, null, 2)], { type: 'application/json' })
    );
    const anchor = document.createElement('a');
    anchor.href = url;
    anchor.download = 'pandrator-translation-review-draft.json';
    anchor.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  /** What was typed in passages the file does not mention always stays. */
  function useFile(draft: StoredDraft, keepTyped: boolean) {
    const typed = changes;
    const inFile = new Set(draft.changes.map((change) => change.segment_id));
    applyDraft(draft);
    for (const { segment_id, text } of typed)
      if (keepTyped || !inFile.has(segment_id)) drafts[segment_id] = text;
    pendingImport = null;
    notice = 'Corrections loaded from the file.';
  }
  async function loadDraftFile(event: Event) {
    const input = event.currentTarget as HTMLInputElement;
    const file = input.files?.[0];
    input.value = '';
    if (!file || !preview) return;
    const version = ++importVersion;
    importing = true;
    error = '';
    try {
      let raw: unknown;
      try {
        raw = JSON.parse(await file.text());
      } catch {
        throw new Error('This file is not a valid translation review draft.');
      }
      if (version !== importVersion) return;
      const draft = parseDraft(raw);
      if (draft.link_id !== page.params.id)
        throw new Error(
          'This corrections file was made for another review link.'
        );
      if (
        draft.target_artifact_id !== preview.target_artifact_id ||
        draft.expected_source_hash !== preview.target_hash
      )
        throw new Error(
          'This corrections file was made for another translation target.'
        );
      if (version !== importVersion) return;
      const typed = new Map(
        changes.map(({ segment_id, text }) => [segment_id, text])
      );
      const clashes = draft.changes.filter(
        ({ segment_id, text }) =>
          typed.has(segment_id) && typed.get(segment_id) !== text
      ).length;
      if (clashes) pendingImport = { draft, clashes };
      else useFile(draft, true);
    } catch (caught) {
      if (version !== importVersion) return;
      error =
        caught instanceof Error
          ? caught.message
          : 'The corrections file could not be loaded.';
    } finally {
      if (version === importVersion) importing = false;
    }
  }
  guardEditorNavigation({
    dirty: () => changes.length > 0,
    pending: () => saving,
    requestLeave
  });
  async function refreshLatestSubmission() {
    try {
      const list = await publicLinkApi.ownSubmissions(page.params.id!, 0, 1);
      if (!list.items.length) {
        latestSubmission = undefined;
        return;
      }
      latestSubmission = await publicLinkApi.ownSubmission(
        page.params.id!,
        list.items[0].submission_id
      );
    } catch (caught) {
      failed(caught);
    }
  }
  /** The program may have prepared a copy that this browser plays. */
  async function retryVideo() {
    error = '';
    try {
      const data = await publicLinkApi.preview(page.params.id!, offset);
      videoError = '';
      video = data.video;
      await tick();
      player?.load();
    } catch (caught) {
      failed(caught);
    }
  }
  async function initial() {
    await load();
    if (preview) await refreshLatestSubmission();
  }
  async function turnTo(next: number) {
    await load(next);
    if (error) return;
    await tick();
    passages?.scrollIntoView({ block: 'start' });
    passages?.focus({ preventScroll: true });
  }
  async function load(next = offset) {
    loading = true;
    error = '';
    try {
      const data = await publicLinkApi.preview(page.params.id!, next);
      preview = data;
      video ??= data.video;
      offset = next;
      if (!draftInitialized) {
        draftInitialized = true;
        const stored = readStoredDraft(
          page.params.id!,
          data.target_artifact_id
        );
        if (stored) {
          applyDraft(stored);
          notice = 'Unsent corrections were restored.';
        }
      }
      for (const item of data.items) {
        if (!(item.id in originals)) originals[item.id] = item.text;
        if (!(item.id in drafts)) drafts[item.id] = item.text;
      }
    } catch (caught) {
      failed(caught);
    } finally {
      loading = false;
    }
  }
  /** Without changes it says that everything was read and nothing has to change. */
  async function save(nothingToCorrect = false): Promise<boolean> {
    if (!preview || saving || importing) return false;
    if (nothingToCorrect ? changes.length : !changes.length) return false;
    saving = true;
    error = '';
    try {
      const accepted = changes;
      const signature = signatureFor(accepted, reviewer, preview.target_hash);
      let key = submissionKey;
      if (signature !== submissionSignature) {
        key = createId();
        submissionKey = key;
        submissionSignature = signature;
      }
      await publicLinkApi.submit(
        page.params.id!,
        {
          expected_source_hash: preview.target_hash,
          changes: accepted,
          reviewer_label: reviewer.trim() || null
        },
        attempt,
        key
      );
      removeStoredDraft(page.params.id!, preview.target_artifact_id);
      for (const item of accepted) originals[item.segment_id] = item.text;
      notice = nothingToCorrect
        ? 'Sent: you have read the translation and found nothing to correct.'
        : 'Corrections submitted for review. The selected project subtitles have not changed.';
      submitted = true;
      attempt = new ApiMutationAttempt();
      submissionKey = createId();
      submissionSignature = '';
      await refreshLatestSubmission();
      return true;
    } catch (caught) {
      failed(caught);
      return false;
    } finally {
      saving = false;
    }
  }
  function discardDraft() {
    importVersion += 1;
    importing = false;
    if (preview) removeStoredDraft(page.params.id!, preview.target_artifact_id);
    drafts = { ...originals };
    submissionKey = createId();
    submissionSignature = '';
  }
  async function leave() {
    try {
      await publicLinkApi.leave(page.params.id!);
      clearProjectLink();
      const { appState } = await import('$lib/app-state.svelte');
      await appState.initialize();
      await goto('/');
    } catch (caught) {
      failed(caught);
    }
  }
  async function saveAndLeave() {
    const action = pendingLeave;
    if (await save()) {
      pendingLeave = null;
      action?.();
    }
  }
  $effect(() => {
    if (!preview) return;
    const key = draftStorageKey(page.params.id!, preview.target_artifact_id);
    const pending = changes;
    const signature = signatureFor(pending, reviewer, preview.target_hash);
    let activeKey = submissionKey;
    if (submissionSignature === '') {
      submissionSignature = signature;
    } else if (submissionSignature !== signature) {
      activeKey = createId();
      submissionKey = activeKey;
      submissionSignature = signature;
    }
    try {
      if (typeof localStorage === 'undefined') return;
      if (submitted || pending.length === 0) {
        localStorage.removeItem(key);
        return;
      }
      const draft: StoredDraft = {
        link_id: page.params.id!,
        target_artifact_id: preview.target_artifact_id,
        expected_source_hash: preview.target_hash,
        reviewer_label: reviewer,
        changes: pending,
        submission_key: activeKey,
        submission_signature: signature
      };
      localStorage.setItem(key, JSON.stringify(draft));
    } catch {
      /* Storage is unavailable or full; the review still works. */
    }
  });
  onMount(() => {
    if (activeProjectLink()?.id !== page.params.id) {
      loading = false;
      error = 'Open the complete review link to start a visitor session.';
    } else void initial();
    const heartbeat = setInterval(() => {
      if (
        changes.length &&
        !submitted &&
        !saving &&
        document.visibilityState === 'visible'
      )
        void apiJson<{ authenticated: boolean }>('/auth/status')
          .then((status) => {
            if (!status.authenticated) {
              sessionEnded = true;
              error =
                'Visitor access has ended. Your draft is preserved; reopen access below or download the draft.';
            }
          })
          .catch(failed);
    }, 300000);
    return () => clearInterval(heartbeat);
  });
</script>

<main class="mx-auto flex min-h-screen max-w-6xl flex-col gap-4 p-4 sm:p-6">
  <header
    class="sticky top-0 z-10 -mx-4 flex flex-wrap items-center justify-between gap-3 border-b border-[var(--line)] bg-[var(--paper)] px-4 py-3 sm:-mx-6 sm:px-6"
  >
    <div>
      <h1 class="text-2xl font-semibold">Review subtitle translation</h1>
      <p class="muted mt-1 text-sm">
        {preview?.label ?? 'Shared translation'} · Text corrections only · Saved changes
        require project-editor acceptance.
      </p>
    </div>
    <div class="flex gap-2">
      <button
        class="btn btn-secondary"
        onclick={() => requestLeave(() => void leave())}
        disabled={saving}>Leave review</button
      >{#if !submitted}<button
          class="btn btn-primary"
          onclick={() => void save()}
          disabled={saving || importing || changes.length === 0}
          >{saving
            ? 'Submitting…'
            : importing
              ? 'Loading corrections…'
              : `Submit corrections${changes.length ? ` (${changes.length})` : ''}`}</button
        >{#if preview && !changes.length}<button
            class="btn btn-secondary"
            onclick={() => void save(true)}
            disabled={saving || importing}>Nothing to correct</button
          >{/if}{/if}
    </div>
    {#if preview && !preview.target_is_head}<p
        role="alert"
        class="w-full rounded-xl border border-[var(--warning)]/40 p-2 text-sm text-[var(--warning)]"
      >
        {staleWarning}
      </p>{/if}
  </header>
  {#if !submitted}<label class="text-sm"
      >Your name or review label (optional)<input
        class="input mt-1 block w-full max-w-md"
        bind:value={reviewer}
        maxlength="80"
        disabled={saving}
      /><span class="muted text-xs"
        >This is an unverified attribution label. Changes across pages are
        submitted together when you finish your review.</span
      ></label
    >{/if}
  {#if error}<p
      role="alert"
      class="rounded-xl border border-[var(--danger)]/40 p-3 text-[var(--danger)]"
    >
      {error}
    </p>{/if}
  {#if notice}<p role="status" class="rounded-xl bg-[var(--accent-soft)] p-3">
      {notice}
    </p>{/if}
  {#if sessionEnded}<form
      class="surface rounded-xl p-4"
      onsubmit={(event) => {
        event.preventDefault();
        void renew();
      }}
    >
      <p class="text-sm">
        Your unsaved corrections are still here. Paste the original review link
        to renew visitor access.
      </p>
      <label class="mt-3 block text-sm"
        >Original review link<input
          class="input mt-1 w-full"
          type="url"
          bind:value={renewalLink}
          disabled={saving}
          autocomplete="off"
          spellcheck="false"
        /></label
      ><button
        class="btn btn-secondary mt-3"
        disabled={saving || !renewalLink.trim()}
        >Renew access and keep draft</button
      >
    </form>{/if}
  {#if preview && !submitted}<div class="flex flex-wrap items-center gap-2">
      <button
        class="btn btn-secondary"
        onclick={downloadDraft}
        disabled={saving || importing || changes.length === 0}
        >Download unsaved draft</button
      ><label class="btn btn-secondary">
        Load corrections from a file<input
          class="sr-only"
          type="file"
          accept=".json,application/json"
          aria-label="Load corrections from a file"
          onchange={loadDraftFile}
          disabled={saving || importing}
        />
      </label>
    </div>{/if}
  {#if latestSubmission}<section
      class="surface rounded-xl p-4"
      aria-label="Your latest submission"
    >
      <h2 class="text-lg font-semibold">Your latest submission</h2>
      <p class="muted mt-1 text-sm">
        {latestSubmission.submission.change_count
          ? `${latestSubmission.submission.change_count} passages`
          : 'Read, nothing to correct'} · Status:
        {latestSubmission.submission.status} · {new Date(
          apiTimestamp(latestSubmission.submission.created_at)
        ).toLocaleString()}
      </p>
      {#if latestSubmission.submission.status === 'rejected' && latestSubmission.submission.rejection_note}<p
          class="mt-2 text-sm"
        >
          <strong>Rejection note:</strong>
          {latestSubmission.submission.rejection_note}
        </p>{/if}
      <ul class="mt-3 space-y-2">
        {#each latestSubmission.changes as change (change.segment_id)}<li
            class="rounded-xl border border-[var(--line)] p-3"
          >
            <div class="muted text-xs font-semibold">
              {change.ordinal === null
                ? 'Saved passage'
                : `Passage ${change.ordinal + 1}`}
            </div>
            <pre
              class="mt-1 whitespace-pre-wrap break-words text-sm">{change.after}</pre>
          </li>{/each}
      </ul>
      {#if latestSubmission.total > latestSubmission.changes.length}<p
          class="muted mt-2 text-xs"
        >
          Showing the first {latestSubmission.changes.length} of
          {latestSubmission.total} corrections.
        </p>{/if}
    </section>{/if}
  {#if loading}<p role="status">Loading translation…</p>{/if}
  {#if submitted}<section class="surface rounded-xl p-6">
      <h2 class="text-xl font-semibold">Review submitted</h2>
      <p class="muted mt-2">
        The project editor sees what you have sent. You can leave this review or
        close the window.
      </p>
    </section>{/if}
  {#if preview && !submitted}{#if video}<div>
        <!-- svelte-ignore a11y_media_has_caption --><video
          class="aspect-video max-h-80 w-full rounded-xl bg-black"
          controls
          preload="metadata"
          src={projectLinkUrl(video.content_url)}
          aria-label="Video of this translation"
          bind:this={player}
          onerror={() =>
            (videoError = 'Your browser could not play this video.')}
        ></video>
        {#if videoError}<p role="alert" class="mt-1 text-sm">
            {videoError}
            <button class="btn btn-sm btn-secondary" onclick={retryVideo}
              >Try again</button
            >
          </p>{/if}
      </div>{:else if preview.video_allowed}<p class="muted text-sm">
        The video is no longer available.
      </p>{/if}
    {#if preview.original === 'unavailable'}<p class="muted text-sm">
        The original text is no longer available.
      </p>{/if}
    <div
      class="scroll-mt-24 space-y-3 outline-none"
      role="group"
      tabindex="-1"
      aria-label="Translation passages"
      bind:this={passages}
    >
      {#each preview.items as item (item.id)}<article
          class="surface rounded-xl p-4"
        >
          <label
            class="block text-sm font-semibold"
            for={`passage-${item.ordinal}`}
            >Passage {item.ordinal + 1}<span class="muted ml-3 font-normal"
              >{item.start_ms === null || item.end_ms === null
                ? 'Untimed passage'
                : `${(item.start_ms / 1000).toFixed(2)}–${(item.end_ms / 1000).toFixed(2)} s`}</span
            ></label
          >{#if preview.original === 'shown'}<p
              id={`original-${item.ordinal}`}
              class="muted mt-2 whitespace-pre-wrap break-words text-sm"
            >
              {item.original ?? 'There is no original text at this time.'}
            </p>{/if}<textarea
            id={`passage-${item.ordinal}`}
            class="input mt-2 min-h-24 w-full"
            aria-label={`Translation passage ${item.ordinal + 1}`}
            aria-describedby={preview.original === 'shown'
              ? `original-${item.ordinal}`
              : undefined}
            bind:value={drafts[item.id]}
            disabled={saving}
            maxlength="20000"></textarea>
        </article>{/each}
    </div>
    <nav
      class="sticky bottom-0 flex items-center justify-end gap-3 bg-[var(--paper)] py-3"
      aria-label="Translation pages"
    >
      <span class="mr-auto text-sm"
        >{range} · {changes.length} unsaved changes</span
      ><button
        class="btn btn-secondary"
        disabled={loading || saving || offset === 0}
        onclick={() => void turnTo(Math.max(0, offset - 50))}>Previous</button
      ><button
        class="btn btn-secondary"
        disabled={loading || saving || offset + 50 >= preview.total}
        onclick={() => void turnTo(offset + 50)}>Next</button
      >
    </nav>{/if}
</main>
{#if pendingLeave}<UnsavedChangesDialog
    busy={saving}
    {error}
    onsave={saveAndLeave}
    oncancel={() => (pendingLeave = null)}
    ondiscard={() => {
      const action = pendingLeave;
      pendingLeave = null;
      discardDraft();
      action?.();
    }}
    saveLabel="Submit and leave"
    description="Submit your corrections for project-editor review, discard this unsaved draft, or keep editing."
  />{/if}
{#if pendingImport}{@const { draft, clashes } = pendingImport}<ChoiceDialog
    title="Which text should stay?"
    description={`The file has a different text for ${clashes === 1 ? 'one passage' : `${clashes} passages`} that you have changed here. Your other corrections stay either way.`}
    oncancel={() => (pendingImport = null)}
    choices={[
      { label: 'Keep mine', onselect: () => useFile(draft, true) },
      {
        label: 'Use the file',
        onselect: () => useFile(draft, false),
        primary: true
      }
    ]}
  />{/if}
