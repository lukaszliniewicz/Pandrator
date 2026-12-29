<script lang="ts">
  import { untrack } from 'svelte';
  import { appState } from './app-state.svelte';
  import {
    askTranscription,
    type TranscriptionAnswer
  } from './transcription-readiness-api';

  let {
    settings = {},
    sessionId,
    wordTimes = true,
    /** The page has already said that the engine cannot do the language. */
    languageSaid = false,
    /** Links open beside a dialog whose choices would otherwise be lost. */
    newTab = false,
    note = '',
    /** Another number when the saved settings have changed. */
    version = 0,
    /** Quick Transcribe works in the person's own workspace, whichever is open. */
    privately = false,
    onuse,
    answer = $bindable(null),
    /** Until the first answer for these settings. */
    checking = $bindable(true)
  }: {
    settings?: Record<string, unknown>;
    sessionId?: string;
    wordTimes?: boolean;
    languageSaid?: boolean;
    newTab?: boolean;
    note?: string;
    version?: number;
    privately?: boolean;
    onuse: (engine: string, name: string) => unknown;
    answer?: TranscriptionAnswer | null;
    checking?: boolean;
  } = $props();

  const selection = $derived(JSON.stringify(settings));
  const canConnect = $derived(
    !appState.collaborationEnabled ||
      (Boolean(appState.activeWorkspace?.allowed_actions.includes('manage')) &&
        (!privately || appState.activeWorkspace?.kind === 'personal'))
  );
  const target = $derived(newTab ? '_blank' : undefined);
  let asked = $state(0);
  let unknown = $state(false);
  let answered = '';

  $effect(() => {
    const selected = JSON.parse(selection) as Record<string, unknown>;
    const id = sessionId;
    const timed = wordTimes;
    const workspaceId =
      appState.collaborationEnabled && !privately
        ? appState.activeWorkspaceId
        : undefined;
    void asked;
    const question = JSON.stringify([
      selected,
      id,
      timed,
      workspaceId,
      version
    ]);
    if (question !== answered) {
      // What was said about other settings does not hold for these.
      answer = null;
      checking = true;
    }
    const controller = new AbortController();
    void askTranscription(selected, {
      sessionId: id,
      workspaceId,
      wordTimes: timed,
      signal: controller.signal
    })
      .then((result) => {
        if (controller.signal.aborted) return;
        answer = result;
        answered = question;
        checking = false;
        unknown = false;
      })
      // The start itself is checked too, so nothing is held up by a failure.
      .catch(() => {
        if (controller.signal.aborted) return;
        answer = null;
        answered = '';
        checking = false;
        unknown = true;
      });
    return () => controller.abort();
  });

  // Somebody may have installed an engine in another tab.
  function lookAgain() {
    if (untrack(() => answer?.state) === 'missing') asked += 1;
  }

  const placeNote = (place: string) =>
    place === 'account' ? ' (your recording is sent there)' : '';
</script>

<svelte:window onfocus={lookAgain} />

<div
  role="status"
  aria-label="Transcription check"
  aria-busy={checking}
  class="[&>*]:mt-4"
>
  {#if answer?.state === 'missing'}
    <div class="rounded-xl border border-[var(--warning)] p-4 text-sm">
      {#if !(languageSaid && answer.code === 'language_unsupported')}<p>
          {answer.message}
          {note}
        </p>{/if}
      <div class="mt-3 flex flex-wrap gap-2 empty:hidden">
        {#each answer.alternatives.slice(0, 3) as other (other.id)}<button
            type="button"
            class="btn btn-sm btn-secondary"
            onclick={() => void onuse(other.id, other.name)}
            >Use {other.name}{placeNote(other.place)}</button
          >{/each}
        {#if answer.code === 'engine_missing' && appState.isAdministrator}<a
            class="btn btn-sm btn-secondary"
            {target}
            href="/providers?tab=local#component-crispasr">Install an engine</a
          >{/if}
        {#if answer.code === 'key_missing' && canConnect}<a
            class="btn btn-sm btn-secondary"
            {target}
            href="/providers?tab=external&service=stt">Enter the API key</a
          >{:else if answer.code === 'engine_missing' && canConnect && !answer.alternatives.some((item) => item.place === 'account')}<a
            class="btn btn-sm btn-secondary"
            {target}
            href="/providers?tab=external&service=stt"
            >Connect a cloud service</a
          >{/if}
      </div>
      {#if answer.code === 'engine_missing' && !appState.isAdministrator}<p
          class="muted mt-2"
        >
          An Administrator can install an engine.
        </p>{/if}
    </div>
  {:else if answer?.download}
    <p class="muted text-sm">
      The model of {answer.engine_name || 'the engine'} is downloaded when the transcription
      starts, so the first one takes longer.
    </p>
  {:else if unknown && !checking}
    <p class="muted text-sm">
      Pandrator could not find out whether everything for the transcription is
      there. You can start it; it says so if something is missing.
    </p>
  {/if}
</div>
