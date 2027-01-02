<script lang="ts">
  import { apiTimestamp } from './run-metrics';
  import { onMount, untrack } from 'svelte';
  import ReviewWorkspace from './ReviewWorkspace.svelte';
  import { ApiError, ApiMutationAttempt, createId, apiJson } from './api';
  import {
    publicLinkApi,
    type ListedProjectLink,
    type ProjectLink,
    type ReviewSubmission,
    type SubmissionDetail
  } from './public-link-api';
  import { appState } from './app-state.svelte';
  import { artifactApi } from './domain-api';
  import { sourceState } from './session-flow';
  import { errorMessage } from './errors';
  let {
    projectId,
    sessionId,
    projectName,
    canManage,
    onclose,
    onNamedShare
  }: {
    projectId: string;
    sessionId: string;
    projectName: string;
    canManage: boolean;
    onclose: () => void;
    onNamedShare?: () => void;
  } = $props();
  let tab = $state<'links' | 'reviews'>(
    untrack(() => (canManage ? 'links' : 'reviews'))
  );
  let links = $state<ListedProjectLink[]>([]);
  let submissions = $state<ReviewSubmission[]>([]);
  let detail = $state<SubmissionDetail>();
  let detailId = $state('');
  let rejectNote = $state('');
  // What to do with sentences that somebody else has changed as well.
  let decided = $state<Record<string, 'keep' | 'take'>>({});
  const open = $derived((detail?.undecided ?? []).filter((id) => !decided[id]));
  let status = $state('pending');
  let offset = $state(0);
  let mode = $state<ProjectLink['mode']>('review_translation');
  let modeChosen = false;
  let label = $state('');
  let days = $state(7);
  let translation = $state('');
  let showOriginal = $state(true);
  let allowVideo = $state(false);
  let hasVideo = $state(false);
  let error = $state('');
  let notice = $state('');
  let url = $state('');
  let busy = $state(false);
  let loading = $state(true);
  // The same request sent again after a lost answer must name the same link.
  let request = { body: '', key: '' };
  // The link whose revocation waits for a second press.
  let revoking = $state('');
  let loads = 0;
  const decision = new ApiMutationAttempt();
  const WHY_ENDED: Record<NonNullable<ListedProjectLink['ended']>, string> = {
    revoked: 'Revoked',
    expired: 'Expired',
    password_changed:
      'No longer works, because the password of the person who created it has changed',
    issuer_left:
      'No longer works, because the person who created it may no longer share this project',
    translation_changed:
      'No longer works, because the translation has changed since',
    unavailable: 'No longer works'
  };
  function linkState(link: ListedProjectLink): string {
    if (link.ended) return WHY_ENDED[link.ended];
    return apiTimestamp(link.expires_at) < Date.now()
      ? WHY_ENDED.expired
      : `Expires ${new Date(apiTimestamp(link.expires_at)).toLocaleString()}`;
  }
  function handedIn(changes: number): string {
    if (!changes) return 'Read, nothing to correct';
    return changes === 1 ? '1 change' : `${changes} changes`;
  }
  function reviewAccess(link: ListedProjectLink) {
    const shown = [
      link.original_artifact_id && 'the original text',
      link.video_artifact_id && 'the video'
    ].filter(Boolean);
    return `Translation review${shown.length ? ` with ${shown.join(' and ')}` : ''}`;
  }
  async function load() {
    const current = ++loads;
    loading = true;
    error = '';
    try {
      const [access, reviews] = await Promise.all([
        canManage
          ? publicLinkApi.list(projectId)
          : Promise.resolve({ items: [] }),
        publicLinkApi.submissions(projectId, status, offset)
      ]);
      if (current !== loads) return;
      links = access.items;
      submissions = reviews.items;
    } catch (caught) {
      if (current === loads) error = errorMessage(caught);
    } finally {
      if (current === loads) loading = false;
    }
  }
  async function loadTranslation() {
    try {
      const workflow = await apiJson<{
        stages: {
          key: string;
          selected_artifact_id?: string | null;
          artifact?: { id: string } | null;
        }[];
      }>(`/sessions/${sessionId}/workflow`);
      const stage = workflow.stages.find((item) => item.key === 'translate');
      translation = stage?.selected_artifact_id ?? stage?.artifact?.id ?? '';
      // Do not start on a choice that cannot be made in this project.
      if (!modeChosen)
        mode = translation ? 'review_translation' : 'manage_project';
    } catch {
      translation = '';
    }
  }
  async function loadVideo() {
    try {
      hasVideo = (await sourceState(sessionId)).subtitle.has_video;
    } catch {
      hasVideo = false;
    }
  }
  async function create() {
    busy = true;
    error = '';
    notice = '';
    url = '';
    try {
      const body = {
        label: label.trim(),
        mode,
        expires_in_days: days,
        ...(mode === 'review_translation'
          ? {
              target_artifact_id: translation,
              show_original: showOriginal,
              allow_video: hasVideo && allowVideo
            }
          : {})
      };
      if (request.body !== JSON.stringify(body))
        request = { body: JSON.stringify(body), key: createId() };
      const result = await publicLinkApi.create(projectId, {
        ...body,
        request_key: request.key
      });
      url = result.url ?? '';
      notice = url
        ? 'Copy this link now. Its secret is shown only once.'
        : 'This request already created a link. Its secret cannot be recovered; revoke it and create a new one if necessary.';
      request = { body: '', key: '' };
      // Every browser plays this copy; until it is ready the link plays the file.
      if (result.link.video_artifact_id)
        void artifactApi
          .videoPreview(result.link.video_artifact_id)
          .catch(() => undefined);
      await load();
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      busy = false;
    }
  }
  async function revoke(link: ProjectLink) {
    busy = true;
    error = '';
    revoking = '';
    try {
      await publicLinkApi.revoke(link);
      await load();
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      busy = false;
    }
  }
  async function inspect(id: string, at = 0) {
    busy = true;
    error = '';
    try {
      const next = await publicLinkApi.submission(id, at);
      if (detailId !== id) rejectNote = '';
      // A choice holds for the text on which it was made.
      if (
        detailId !== id ||
        next.selected_artifact_id !== detail?.selected_artifact_id ||
        next.selected_hash !== detail?.selected_hash ||
        next.selected_revision !== detail?.selected_revision
      )
        decided = {};
      detail = next;
      detailId = id;
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      busy = false;
    }
  }
  async function decide(action: 'accept' | 'reject') {
    if (!detail) return;
    busy = true;
    error = '';
    try {
      await publicLinkApi.decide(
        detail,
        action,
        decision,
        action === 'reject' ? rejectNote : undefined,
        decided
      );
      notice =
        action === 'accept'
          ? 'Corrections accepted. Exports and voiceovers use the corrected translation from now on.'
          : 'Submission rejected; the project translation is unchanged.';
      rejectNote = '';
      await load();
      detail = await publicLinkApi.submission(detailId, detail.offset);
    } catch (caught) {
      const reason = errorMessage(caught);
      // Somebody saved meanwhile: show what the text reads now before asking again.
      if (caught instanceof ApiError && caught.status === 409)
        await inspect(detailId, detail.offset);
      error = reason;
    } finally {
      busy = false;
    }
  }
  async function copy() {
    try {
      await navigator.clipboard.writeText(url);
      notice = 'Link copied. Send it privately to its intended recipient.';
    } catch {
      notice = 'Select and copy the link from the field below.';
    }
  }
  onMount(() => {
    void load();
    if (canManage) {
      void loadTranslation();
      void loadVideo();
    }
  });
</script>

<ReviewWorkspace
  titleId="project-links-title"
  closeLabel="Close project sharing"
  {onclose}
  {busy}
>
  {#snippet header()}<div>
      <h2 id="project-links-title" class="text-xl font-semibold">
        Share and review
      </h2>
      <p class="muted text-sm">{projectName}</p>
    </div>{/snippet}
  {#snippet notices()}
    {#if error}<p role="alert" class="p-3 text-[var(--danger)]">
        {error}
      </p>{/if}
    {#if notice}<p role="status" class="bg-[var(--accent-soft)] p-3 text-sm">
        {notice}
      </p>{/if}
  {/snippet}
  <div class="min-h-0 flex-1 overflow-auto p-4 sm:p-6">
    <nav class="mb-5 flex flex-wrap gap-2" aria-label="Sharing sections">
      {#if canManage}<button
          class="btn btn-secondary"
          aria-pressed={tab === 'links'}
          onclick={() => {
            tab = 'links';
            detail = undefined;
            notice = '';
            void load();
          }}>Access links</button
        >{/if}
      <button
        class="btn btn-secondary"
        aria-pressed={tab === 'reviews'}
        onclick={() => {
          tab = 'reviews';
          detail = undefined;
          notice = '';
          void load();
        }}>Submitted corrections</button
      >
      {#if onNamedShare}<button
          class="btn btn-secondary ml-auto"
          onclick={onNamedShare}>Named account access</button
        >{/if}
    </nav>
    {#if loading && !(tab === 'links' ? links : submissions).length}<p
        role="status"
      >
        Loading sharing…
      </p>{/if}
    {#if tab === 'links'}
      <p class="muted text-sm">
        Anyone holding a link can use its stated access. Create a separately
        labelled link for each recipient. Revocation stops new access; admitted
        processing work follows the normal project job rules.
      </p>
      {#if appState.publicLinksEnabled}<form
          class="mt-4 grid gap-4 rounded-xl border border-[var(--line)] p-4 sm:grid-cols-2"
          onsubmit={(event) => {
            event.preventDefault();
            void create();
          }}
        >
          <label class="text-sm font-semibold"
            >Recipient or purpose<input
              class="input mt-1 w-full"
              bind:value={label}
              maxlength="80"
              required
              disabled={busy}
            /></label
          >
          <label class="text-sm font-semibold"
            >Link access<select
              class="input mt-1 w-full"
              bind:value={mode}
              onchange={() => (modeChosen = true)}
              disabled={busy}
              ><option value="review_translation"
                >Review this translation</option
              ><option value="manage_project">Manage project</option></select
            ></label
          >
          <label class="text-sm font-semibold"
            >Expires after (days)<input
              class="input mt-1 w-full"
              type="number"
              min="1"
              max="30"
              bind:value={days}
              disabled={busy}
            /></label
          >
          {#if mode === 'review_translation'}<div
              class="flex flex-wrap gap-x-6 gap-y-2 text-sm sm:col-span-2"
            >
              <label class="flex items-center gap-2"
                ><input
                  type="checkbox"
                  bind:checked={showOriginal}
                  disabled={busy}
                />Show the original text</label
              ><label
                class="flex items-center gap-2"
                class:invisible={!hasVideo}
                ><input
                  type="checkbox"
                  bind:checked={allowVideo}
                  disabled={busy}
                />Let them play the video</label
              >
            </div>{/if}
          <div class="self-end">
            <button
              class="btn btn-primary"
              disabled={busy ||
                !label.trim() ||
                (mode === 'review_translation' && !translation)}
              >{busy ? 'Creating…' : 'Create link'}</button
            >
          </div>
          <p class="muted text-sm sm:col-span-2">
            {mode === 'manage_project'
              ? 'Management permits editing, processing and exports using configured resources, including paid services. The project itself cannot be moved to the trash through the link; language versions can. Installation, accounts, workspace libraries and further sharing remain private.'
              : translation
                ? 'Reviewers can correct the selected translation in this language version. Saves become pending submissions; a project editor accepts or rejects them.'
                : 'Select a current translation in this language version before creating a review link.'}
          </p>
        </form>{:else}<p
          class="mt-4 rounded-xl border border-[var(--line)] p-3 text-sm"
        >
          New links are off. {#if appState.isAdministrator}Turn them on in <a
              class="font-semibold underline"
              href="/settings">Application settings</a
            >, under Web hosting and public sharing.{:else}An administrator can
            turn them on in Application settings.{/if} What was sent in before can
          still be reviewed.
        </p>{/if}
      {#if url}<div class="mt-4 rounded-xl bg-[var(--accent-soft)] p-4">
          <label class="block text-sm font-semibold"
            >New sharing link<textarea
              class="input mt-2 min-h-20 w-full"
              readonly
              value={url}
              spellcheck="false"></textarea></label
          ><button class="btn btn-secondary mt-2" onclick={copy}
            >Copy link</button
          >
        </div>{/if}
      <h3 class="mt-6 font-semibold">Issued links</h3>
      {#if !loading && links.length === 0}<p class="muted mt-2 text-sm">
          No links have been issued.
        </p>{/if}
      <ul class="mt-3 space-y-2">
        {#each links as link (link.id)}<li
            class="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[var(--line)] p-3"
          >
            <div>
              <strong>{link.label}</strong>
              <p class="muted text-sm">
                {link.mode === 'manage_project'
                  ? 'Project management'
                  : reviewAccess(link)} · {linkState(link)}
              </p>
            </div>
            {#if revoking === link.id}<div
                class="flex flex-wrap items-center gap-2 text-sm"
              >
                <span>Nobody can open this link afterwards.</span>
                <button
                  class="btn btn-secondary"
                  disabled={busy}
                  onclick={() => void revoke(link)}>Revoke link</button
                ><button
                  class="btn btn-quiet"
                  disabled={busy}
                  onclick={() => (revoking = '')}>Keep it</button
                >
              </div>{:else}<button
                class="btn btn-secondary"
                disabled={busy || Boolean(link.revoked_at)}
                onclick={() => (revoking = link.id)}
                aria-label={`Revoke the link for ${link.label}`}
                >{link.revoked_at ? 'Revoked' : 'Revoke'}</button
              >{/if}
          </li>{/each}
      </ul>
    {:else if detail}
      <button
        class="btn btn-secondary"
        onclick={() => {
          detail = undefined;
        }}
        disabled={busy}>Back to submissions</button
      >
      <p class="mt-4 text-sm">
        {handedIn(detail.submission.change_count)} · {detail.submission.status} ·
        Reviewer label: {detail.submission.reviewer_label || 'Not supplied'} (unverified)
      </p>
      {#if detail.submission.status === 'rejected' && detail.submission.rejection_note}
        <p class="mt-2 text-sm">
          <strong>Rejection note:</strong>
          {detail.submission.rejection_note}
        </p>
      {/if}
      {#if detail.source_unavailable}<p role="status" class="mt-3 text-sm">
          The pinned source is unavailable. Saved corrections remain visible;
          acceptance is blocked.
        </p>
      {:else if detail.submission.status === 'pending' && !detail.selected_artifact_id}<p
          role="status"
          class="mt-3 text-sm"
        >
          This language has no translation in use at the moment. Choose one in
          the project before you accept corrections.
        </p>
      {:else if detail.undecided.length}<div role="status" class="mt-3 text-sm">
          <p>
            {detail.undecided.length === 1
              ? 'One sentence has'
              : `${detail.undecided.length} sentences have`} been changed by somebody
            else as well. Choose which text stays{open.length
              ? ` (${open.length} to go)`
              : ''}. All other corrections fit the present translation.
          </p>
          {#if open.length}<button
              class="btn btn-sm btn-secondary mt-2"
              disabled={busy}
              onclick={() => {
                for (const id of open) decided[id] = 'keep';
              }}>Keep the present text for the rest</button
            >{/if}
        </div>{/if}
      <div class="mt-4 space-y-3">
        {#each detail.changes as change (change.segment_id)}<article
            class="rounded-xl border border-[var(--line)] p-3"
          >
            <h3 class="mb-2 text-sm font-semibold">
              {change.ordinal === null
                ? 'Saved passage'
                : `Passage ${change.ordinal + 1}`}
            </h3>
            <div class="grid gap-3 md:grid-cols-2">
              <div>
                <h4 class="muted text-xs font-semibold">What they read</h4>
                <pre
                  class="mt-1 whitespace-pre-wrap break-words text-sm">{change.before ??
                    'Source unavailable'}</pre>
              </div>
              <div>
                <h4 class="muted text-xs font-semibold">
                  Submitted correction
                </h4>
                <pre
                  class="mt-1 whitespace-pre-wrap break-words text-sm">{change.after}</pre>
              </div>
            </div>
            {#if change.state === 'already_there'}<p class="muted mt-3 text-sm">
                The present translation reads like this already.
              </p>
            {:else if change.state === 'both_changed' || change.state === 'no_place'}<fieldset
                class="mt-3 border-t border-[var(--line)] pt-3 text-sm"
                disabled={busy}
              >
                <legend class="sr-only"
                  >Passage {(change.ordinal ?? 0) + 1}: which text stays</legend
                >
                <h4 class="muted text-xs font-semibold">It now reads</h4>
                <pre
                  class="mt-1 whitespace-pre-wrap break-words text-sm">{change.present ||
                    'This sentence is no longer there.'}</pre>
                {#if change.state === 'no_place'}<p class="muted mt-2">
                    It was removed, divided or joined, so the correction has to
                    be made by hand if you want it.
                  </p>{/if}
                <div class="mt-2 flex flex-wrap gap-4">
                  <label class="flex items-center gap-2"
                    ><input
                      type="radio"
                      value="keep"
                      name={`stays-${change.segment_id}`}
                      bind:group={decided[change.segment_id]}
                    />Keep the present text</label
                  >{#if change.state === 'both_changed'}<label
                      class="flex items-center gap-2"
                      ><input
                        type="radio"
                        value="take"
                        name={`stays-${change.segment_id}`}
                        bind:group={decided[change.segment_id]}
                      />Use this correction</label
                    >{/if}
                </div>
              </fieldset>{/if}
          </article>{/each}
      </div>
      {#if detail.total}<nav
          class="mt-4 flex justify-end gap-3"
          aria-label="Submitted correction pages"
        >
          <span class="mr-auto text-sm"
            >{detail.offset + 1}–{Math.min(
              detail.offset + detail.limit,
              detail.total
            )} of {detail.total}</span
          ><button
            class="btn btn-secondary"
            disabled={busy || detail.offset === 0}
            onclick={() =>
              void inspect(detailId, Math.max(0, detail!.offset - 50))}
            >Previous</button
          ><button
            class="btn btn-secondary"
            disabled={busy || detail.offset + detail.limit >= detail.total}
            onclick={() => void inspect(detailId, detail!.offset + 50)}
            >Next</button
          >
        </nav>{/if}
      {#if detail.submission.status === 'pending'}<div
          class="mt-6 flex flex-wrap gap-3 border-t border-[var(--line)] pt-4"
        >
          <label class="block w-full text-sm font-semibold"
            >Rejection note (optional)<textarea
              class="input mt-2 min-h-20 w-full font-normal"
              bind:value={rejectNote}
              maxlength="2000"
              disabled={busy}></textarea>
            <span class="muted text-xs"
              >Shown to the visitor if you reject this submission.</span
            ></label
          >
          <button
            class="btn btn-primary"
            disabled={busy ||
              detail.source_unavailable ||
              !detail.selected_artifact_id ||
              open.length > 0}
            onclick={() => void decide('accept')}
            >{detail.total
              ? 'Accept and use reviewed subtitles'
              : 'Mark as read'}</button
          ><button
            class="btn btn-secondary"
            disabled={busy}
            onclick={() => void decide('reject')}>Reject submission</button
          >
          <p class="muted w-full text-sm">
            {detail.total
              ? 'The corrections go into the translation as it is now. The version before them stays in the project.'
              : 'They read the whole text and found nothing to correct. The translation stays as it is.'}
          </p>
        </div>{/if}
    {:else}
      <label class="block max-w-xs text-sm font-semibold"
        >Submission status<select
          class="input mt-1 w-full"
          bind:value={status}
          onchange={() => {
            offset = 0;
            void load();
          }}
          ><option value="pending">Pending review</option><option
            value="accepted">Accepted</option
          ><option value="rejected">Rejected</option></select
        ></label
      >
      {#if !loading && submissions.length === 0}<p class="muted mt-4">
          No {status} submissions.
        </p>{/if}
      <ul class="mt-4 space-y-2">
        {#each submissions as submission}<li
            class="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[var(--line)] p-3"
          >
            <div>
              <strong
                >{submission.reviewer_label ||
                  submission.link_label ||
                  'Translation review'}</strong
              >
              <p class="muted text-sm">
                {handedIn(submission.change_count)} · {new Date(
                  apiTimestamp(submission.created_at)
                ).toLocaleString()} · {submission.status}
              </p>
            </div>
            <button
              class="btn btn-secondary"
              disabled={busy}
              onclick={() => void inspect(submission.submission_id)}
              >Review changes</button
            >
          </li>{/each}
      </ul>
      <nav
        class="mt-4 flex justify-end gap-2"
        aria-label="Submission list pages"
      >
        <button
          class="btn btn-secondary"
          disabled={loading || offset === 0}
          onclick={() => {
            offset = Math.max(0, offset - 25);
            void load();
          }}>Previous</button
        ><button
          class="btn btn-secondary"
          disabled={loading || submissions.length < 25}
          onclick={() => {
            offset += 25;
            void load();
          }}>Next</button
        >
      </nav>
    {/if}
  </div>
</ReviewWorkspace>
