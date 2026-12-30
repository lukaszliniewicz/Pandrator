<script lang="ts">
  import { Bell, X, Pencil, Trash2 } from '@lucide/svelte';
  import { onDestroy, untrack } from 'svelte';
  import { ApiError, ApiMutationAttempt } from './api';
  import { errorMessage } from './errors';
  import { followJob, jobIsActive } from './job-following';
  import { modalFocus } from './modal-focus';
  import { ProjectSoundsStore } from './project-sounds-store.svelte';
  import {
    projectSounds,
    projectSoundMix,
    removeProjectSound,
    restoreProjectSounds,
    runProjectSounds,
    missingPlaceText,
    soundMixText,
    soundPlacementLabel,
    type ProjectSoundPlan,
    type ProjectSoundCue,
    type SoundAnchor,
    type SoundMixStatus
  } from './project-sounds-api';
  import { soundAnchorForSelection } from './sound-selection';
  import type { SpeechSelection } from './speech-annotations';
  import type { GenerationSegment } from './api-models';
  import { soundAudioUrl, cancelSound } from './sound-api';
  import SoundCuePicker from './SoundCuePicker.svelte';
  import AudioPlayer from './AudioPlayer.svelte';
  let {
    sessionId,
    workflowKind,
    workspaceId,
    editable,
    baseArtifactId,
    onmixchange,
    compact = false
  }: {
    sessionId: string;
    workflowKind: string;
    workspaceId?: string;
    editable: boolean;
    baseArtifactId?: string | null;
    onmixchange?: (status: SoundMixStatus | null) => void;
    compact?: boolean;
  } = $props();
  export const store = new ProjectSoundsStore(untrack(() => sessionId));
  let opened = $state(false),
    loading = $state(false),
    busy = $state(false),
    error = $state('');
  let plan = $state<ProjectSoundPlan | null>(null),
    mix = $state<SoundMixStatus | null>(null);
  let target = $state<{
    anchor: SoundAnchor;
    cue?: ProjectSoundCue;
    moved?: boolean;
    itemId?: string;
  } | null>(null);
  let jobId = $state(''),
    stopping = $state(false),
    jobError = $state('');
  /** A sound that gets a new place: the next one chosen in the list. */
  let moving = $state<ProjectSoundCue | null>(null);
  /** The sound that was removed last, with the versions before and after it. */
  let removed = $state<{
    name: string;
    planId: string;
    revision: number;
  } | null>(null);
  let previewMix = $state(false);
  let alive = true,
    serial = 0,
    mixSerial = 0,
    following: AbortController | undefined;
  const runAttempt = new ApiMutationAttempt();
  const mixText = $derived(mix ? soundMixText(mix) : '');
  export function addSelection(selection: SpeechSelection) {
    if (!editable) return;
    try {
      place(soundAnchorForSelection(selection));
    } catch (failure) {
      error = errorMessage(failure);
      opened = true;
    }
  }
  export function addSegment(item: GenerationSegment) {
    if (editable) place({ kind: 'after_segment', segment_id: item.id });
  }
  function place(anchor: SoundAnchor) {
    target = moving ? { anchor, cue: moving, moved: true } : { anchor };
    moving = null;
  }
  export function editCue(cue: ProjectSoundCue) {
    if (editable) target = { anchor: cue.anchor, cue };
  }
  export function useSaved(anchor: SoundAnchor, itemId: string) {
    if (editable) target = { anchor, itemId };
  }
  export function refresh() {
    store.refresh();
    if (opened) void load();
    else void loadMix();
  }
  function acceptMix(next: SoundMixStatus | null) {
    mix = next;
    previewMix = false;
    onmixchange?.(next);
    // Also a mix that began before this page was opened.
    if (next?.job_id && jobIsActive(next)) followWork(next.job_id);
  }
  async function loadMix(scope = sessionId, base = baseArtifactId) {
    const request = ++mixSerial;
    try {
      const next = await projectSoundMix(scope, base ?? undefined);
      if (
        alive &&
        request === mixSerial &&
        scope === sessionId &&
        base === baseArtifactId
      )
        acceptMix(next);
    } catch {
      if (
        alive &&
        request === mixSerial &&
        scope === sessionId &&
        base === baseArtifactId
      )
        acceptMix(null);
    }
  }
  $effect(() => {
    const scope = sessionId;
    const base = baseArtifactId;
    untrack(() => {
      acceptMix(null);
      void loadMix(scope, base);
    });
  });
  async function load(cursor?: string) {
    const request = ++serial;
    loading = true;
    error = '';
    try {
      const [next, status] = await Promise.all([
        projectSounds(sessionId, cursor),
        projectSoundMix(sessionId, baseArtifactId ?? undefined)
      ]);
      if (!alive || request !== serial) return;
      plan = next;
      acceptMix(status);
    } catch (failure) {
      if (alive && request === serial) error = errorMessage(failure);
    } finally {
      if (alive && request === serial) loading = false;
    }
  }
  /** Follow a mix or a search for places to its end, with the panel open or not. */
  function followWork(id: string) {
    if (jobId === id) return;
    following?.abort();
    following = new AbortController();
    jobId = id;
    stopping = false;
    jobError = '';
    const { signal } = following;
    void followJob(id, {
      signal,
      every: 2000,
      onupdate: (job) => {
        if (mix?.job_id === id && jobIsActive(job)) mix.status = job.status;
      }
    })
      .then((job) => {
        jobId = '';
        // The reason of a failed mix is a part of its status.
        if (job.status === 'failed' && job.kind !== 'sound.mix')
          jobError =
            job.error_message ?? 'The places of the sounds were not found.';
        refresh();
      })
      .catch((failure) => {
        if (signal.aborted) return;
        jobId = '';
        jobError = errorMessage(failure);
      });
  }
  async function stopWork() {
    stopping = true;
    try {
      await cancelSound(jobId);
    } catch (failure) {
      stopping = false;
      error = errorMessage(failure);
    }
  }
  async function run(action: 'render' | 'resolve') {
    if (!plan || busy || jobId) return;
    busy = true;
    error = '';
    jobError = '';
    try {
      const receipt = await runProjectSounds(
        sessionId,
        plan.revision,
        action,
        baseArtifactId ?? undefined,
        runAttempt
      );
      if (!alive) return;
      if (receipt.job_id && jobIsActive(receipt)) {
        if (mix && action === 'render') {
          Object.assign(mix, {
            job_id: receipt.job_id,
            status: receipt.status,
            error: null
          });
          onmixchange?.(mix);
        }
        followWork(receipt.job_id);
      } else refresh();
    } catch (failure) {
      if (alive) error = errorMessage(failure);
    } finally {
      if (alive) busy = false;
    }
  }
  async function remove(cue: ProjectSoundCue) {
    if (!plan?.plan_id || busy) return;
    busy = true;
    const planId = plan.plan_id;
    try {
      const { revision } = await removeProjectSound(
        sessionId,
        plan.revision,
        cue.logical_id
      );
      if (!alive) return;
      removed = { name: cue.sound.name, planId, revision };
      refresh();
    } catch (failure) {
      if (alive) error = errorMessage(failure);
    } finally {
      if (alive) busy = false;
    }
  }
  async function putBack() {
    if (!removed || busy) return;
    busy = true;
    const { name, planId, revision } = removed;
    try {
      await restoreProjectSounds(sessionId, revision, planId);
      if (!alive) return;
      removed = null;
      refresh();
    } catch (failure) {
      if (!alive) return;
      if (failure instanceof ApiError && failure.status === 409) {
        removed = null;
        await load();
        error = `“${name}” was not put back, because the sounds were changed in the meantime. Add it again in its passage.`;
      } else error = errorMessage(failure);
    } finally {
      if (alive) busy = false;
    }
  }
  onDestroy(() => {
    alive = false;
    ++serial;
    ++mixSerial;
    following?.abort();
    store.dispose();
  });
</script>

<button
  class="sound-trigger btn btn-secondary"
  class:compact
  aria-label="Project sounds and music"
  title="Sounds & Music"
  onclick={() => {
    opened = true;
    void load();
  }}
  ><Bell size={14} />{#if !compact}Sounds & Music{/if}</button
>
{#if opened}<div
    class="fixed inset-0 z-[95] grid place-items-center bg-black/45 p-3"
    role="presentation"
    onclick={(event) => {
      if (event.target === event.currentTarget) opened = false;
    }}
  >
    <div
      use:modalFocus={{ onclose: () => (opened = false) }}
      role="dialog"
      aria-modal="true"
      aria-labelledby="project-sounds-title"
      tabindex="-1"
      class="max-h-[90vh] w-full max-w-2xl overflow-auto rounded-2xl border border-[var(--line)] bg-[var(--paper)] p-5 shadow-xl"
    >
      <header class="flex items-center justify-between">
        <h3 id="project-sounds-title" class="text-lg font-semibold">
          Project sounds & music
        </h3>
        <button
          class="btn btn-secondary"
          aria-label="Close project sounds"
          onclick={() => (opened = false)}><X size={16} /></button
        >
      </header>
      <p class="muted my-3 text-sm">
        {workflowKind === 'subtitles'
          ? 'Sounds are previewed separately. Subtitle wording and timing stay intact.'
          : 'The sounds stay when you change the voice. Mixing them again records no speech anew.'}
      </p>
      {#if loading}<p class="muted" role="status">Loading…</p>{/if}
      {#if removed && plan?.revision === removed.revision}<p
          class="mb-2 flex items-center gap-3 text-sm"
          role="status"
        >
          <span class="min-w-0 truncate">“{removed.name}” was removed.</span>
          <button
            class="btn btn-secondary"
            disabled={busy}
            onclick={() => void putBack()}>Undo</button
          >
        </p>{/if}
      {#if plan}
        {#each plan.cues.items as cue (cue.logical_id)}<div
            class="mb-2 flex items-center gap-3 rounded-lg border border-[var(--line)] p-3"
          >
            <div class="min-w-0 flex-1">
              <strong class="block truncate text-sm">{cue.sound.name}</strong>
              <p class="muted text-xs">
                {soundPlacementLabel(cue.anchor)} · {cue.playback.mode ===
                'insert'
                  ? 'Between the words'
                  : 'Over the speech'}{!cue.included
                  ? ' · Left out of the mix'
                  : ''}
              </p>
              {#if cue.placement_status !== 'ready'}<p
                  class="text-xs text-[var(--warning)]"
                >
                  {missingPlaceText(cue)}
                </p>{:else if mix?.shortened_cue_ids?.includes(cue.logical_id)}<p
                  class="muted text-xs"
                >
                  Longer than the recording: fades out at its end.
                </p>{/if}
            </div>
            {#if editable}{#if cue.placement_status !== 'ready'}<button
                  class="btn btn-secondary"
                  disabled={busy}
                  onclick={() => {
                    moving = cue;
                    opened = false;
                  }}>Place again</button
                >{/if}<button
                class="btn btn-secondary"
                aria-label={`Edit ${cue.sound.name}`}
                disabled={busy}
                onclick={() => editCue(cue)}><Pencil size={14} /></button
              ><button
                class="btn btn-secondary"
                aria-label={`Remove ${cue.sound.name}`}
                disabled={busy}
                onclick={() => void remove(cue)}><Trash2 size={14} /></button
              >{/if}
          </div>{/each}
        {#if !plan.cues.items.length}<p class="muted my-4 text-sm">
            {editable
              ? 'Choose Sound effect in a segment or its selection toolbar to add a saved sound.'
              : 'No effects on this page.'}
          </p>{/if}
        {#if plan.cues.next_cursor}<button
            class="btn btn-secondary"
            disabled={busy || loading}
            onclick={() => void load(plan!.cues.next_cursor!)}
            >More sounds</button
          >{/if}
      {/if}
      <div class="mt-4 flex flex-wrap gap-2">
        {#if editable && workflowKind !== 'subtitles'}<button
            class="btn btn-primary"
            disabled={busy || !!jobId || !baseArtifactId || !plan?.revision}
            onclick={() => void run('render')}
            >Mix the sounds into the recording</button
          >{#if workflowKind === 'audiobook'}<button
              class="btn btn-secondary"
              disabled={busy || !!jobId || !plan?.revision}
              onclick={() => void run('resolve')}
              >Find the words in the recordings</button
            >{/if}{/if}
        <a class="btn btn-secondary" href="/sounds">Sounds & Music library</a>
        {#if jobId}<button
            class="btn btn-secondary"
            disabled={stopping}
            onclick={() => void stopWork()}
            >{stopping ? 'Stopping…' : 'Stop'}</button
          >{/if}
      </div>
      {#if !baseArtifactId && workflowKind !== 'subtitles'}<p
          class="muted mt-2 text-xs"
        >
          Assemble the speech audio first. The sounds are mixed into it.
        </p>{/if}
      {#if mix?.artifact_id && ['ready', 'completed'].includes(mix.status)}<div
          class="mt-4"
        >
          {#if previewMix}<AudioPlayer
              src={soundAudioUrl(mix.artifact_id)}
              label="Speech with sound effects"
              preload="none"
            />{:else}<button
              class="btn btn-secondary"
              onclick={() => (previewMix = true)}>Preview sound mix</button
            >{/if}
        </div>{/if}
      {#if jobId && (!mix || mix.job_id !== jobId)}<p
          class="muted mt-3 text-sm"
          role="status"
        >
          Finding the words in the recordings.
        </p>{:else if mixText}<p
          class="mt-3 text-sm"
          class:muted={!mix?.error && !mix?.last_error}
          class:text-[var(--danger)]={mix?.status === 'failed' ||
            Boolean(mix?.last_error)}
          role="status"
        >
          {mixText}
        </p>{/if}
      {#if jobError}<p class="mt-3 text-sm text-[var(--danger)]" role="alert">
          {jobError}
        </p>{/if}
      {#if store.error}<p class="muted mt-3 text-xs" role="status">
          {store.error}
        </p>{/if}
      {#if error}<p class="mt-3 text-sm text-[var(--danger)]" role="alert">
          {error}
        </p>{/if}
    </div>
  </div>{/if}
{#if moving}<div
    class="fixed inset-x-3 bottom-3 z-[90] mx-auto flex max-w-xl flex-wrap items-center gap-3 rounded-xl border border-[var(--line)] bg-[var(--paper-strong)] p-3 text-sm shadow-xl"
    role="status"
  >
    <span class="min-w-0 flex-1"
      >Choose the new place of “{moving.sound.name}”: press Sound effect in a
      passage{workflowKind === 'audiobook'
        ? ', or select words and press it there'
        : ''}.</span
    >
    <button class="btn btn-secondary" onclick={() => (moving = null)}
      >Cancel</button
    >
  </div>{/if}
{#if target}{#key target}<SoundCuePicker
      {sessionId}
      {workflowKind}
      {workspaceId}
      {...target}
      onclose={() => (target = null)}
      onchanged={refresh}
    />{/key}{/if}

<style>
  .sound-trigger.compact {
    width: 1.875rem;
    height: 1.875rem;
    min-width: 1.875rem;
    min-height: 1.875rem;
    padding: 0.42rem;
    border-radius: 0.55rem;
    justify-content: center;
  }
  @media (width < 48rem) {
    .sound-trigger.compact {
      width: 2.75rem;
      height: 2.75rem;
    }
  }
</style>
