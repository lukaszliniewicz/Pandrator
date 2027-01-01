<script lang="ts">
  import { onDestroy, onMount, untrack } from 'svelte';
  import { page } from '$app/state';
  import { useSessionContext } from '$lib/session-context';
  import { appState } from '$lib/app-state.svelte';
  import PerformancePanel from '$lib/PerformancePanel.svelte';
  import { invalidationBus, invalidates } from '$lib/invalidation';
  import { oneReading } from '$lib/one-reading';
  import ParameterLabel from '$lib/ParameterLabel.svelte';
  import {
    speechPlanState,
    notifySessionFlowChange,
    type SpeechPlanState
  } from '$lib/session-flow';
  import { errorMessage } from '$lib/errors';

  const context = useSessionContext();
  let plan = $state<SpeechPlanState | null>(null);
  let loading = $state(true);
  let error = $state('');
  let request = 0;
  let loadedSessionId = '';
  let panel = $state<{ hasBlockDraft: () => boolean }>();
  /** A newer speech plan that waits because a block has unsaved text. */
  let newer = $state<SpeechPlanState | null>(null);
  /** The newer plan the person chose to do without for now. */
  let kept = '';
  /** Something changed while the plan was being read for the first time. */
  let missed = false;
  /** Read again without taking the page away from the person. */
  const loadAgain = oneReading(async () => {
    const id = context.session?.id;
    if (loading) missed = true;
    if (!id || loading) return;
    const serial = ++request;
    try {
      const result = await speechPlanState(id, { summary: true });
      if (serial !== request) return;
      const moved =
        result.selected_revision_id !== plan?.selected_revision_id &&
        Boolean(plan?.selected_revision_id);
      if (moved && panel?.hasBlockDraft()) {
        newer = result.selected_revision_id === kept ? null : result;
        return;
      }
      newer = null;
      plan = result;
    } catch {
      // What is shown stays, and the next change reads again.
    }
  });
  onMount(() =>
    invalidationBus.subscribe((change) => {
      const id = context.session?.id;
      if (
        id &&
        !change.progressOnly &&
        (invalidates(change, 'generation', id) ||
          invalidates(change, 'workflow', id))
      )
        void loadAgain();
    })
  );
  async function load(id: string) {
    const serial = ++request;
    loading = true;
    error = '';
    try {
      const result = await speechPlanState(id, { summary: true });
      if (serial === request) plan = result;
    } catch (caught) {
      if (serial === request) error = errorMessage(caught);
    } finally {
      if (serial === request) loading = false;
      if (serial === request && missed) {
        missed = false;
        void loadAgain();
      }
    }
  }
  $effect(() => {
    const id = context.session?.id;
    if (id && id !== loadedSessionId) {
      loadedSessionId = id;
      plan = null;
      newer = null;
      kept = '';
      untrack(() => void load(id));
    }
  });
  onDestroy(() => {
    request++;
  });
  const busy = $derived(
    context.workflow.snapshot?.stages.some(
      (stage) => stage.status === 'running'
    ) ||
      appState.jobs.some(
        (job) =>
          job.session_id === context.session?.id &&
          ['queued', 'running', 'cancel_requested'].includes(job.status)
      )
  );
</script>

<section
  class="surface rounded-2xl border border-[var(--line)] p-4 sm:p-6"
  aria-label="Annotation workspace"
>
  <header class="mb-6 flex flex-wrap items-start justify-between gap-4">
    <div class="max-w-3xl">
      <h2 class="text-xl font-semibold">
        <ParameterLabel
          section="speech"
          name="workspace"
          label="Speakers &amp; delivery"
          description="Work through narration blocks in a manual or analysed draft. Speaker labels, dialogue and directions are annotations over the accepted text. Save blocks as you go, review the result, then adopt the draft to use it for future recordings."
        />
      </h2>
      <p class="muted mt-2 text-sm">
        Annotate by hand, or check a draft from AI analysis or a connected MCP
        client. Spoken words and block boundaries stay unchanged.
      </p>
    </div>
    <div class="flex flex-wrap gap-2">
      <a
        class="btn btn-secondary"
        href={`/sessions/${page.params.id}#speech-preparation`}>Speech plan</a
      >
      <a
        class="btn btn-secondary"
        href={`/sessions/${page.params.id}/generation`}>Open Generation</a
      >
    </div>
  </header>
  {#if error}<p class="text-sm text-[var(--danger)]" role="alert">
      {error}
      <button
        class="btn btn-secondary"
        onclick={() => context.session && void load(context.session.id)}
        >Retry</button
      >
    </p>
  {:else if loading}<p class="muted text-sm" role="status">
      Loading speech plan…
    </p>
  {:else if context.session?.workflow_kind === 'subtitles'}<p class="muted">
      Use Text &amp; subtitles to edit this project’s cues.
    </p>
  {:else if plan?.selected_revision_id && context.session}
    {#if busy}<p
        class="mb-4 rounded-xl border border-[var(--line)] p-3 text-sm"
        role="status"
      >
        Project work is active. You can read existing annotations; editing and
        adoption become available when it finishes.
      </p>{/if}
    {#if newer}<div
        class="mb-4 flex flex-wrap items-center gap-2 rounded-xl border border-[var(--line)] p-3 text-sm"
        role="status"
      >
        <p class="mr-auto">The speech plan was prepared again.</p>
        <button
          class="btn btn-secondary"
          onclick={() => {
            plan = newer;
            newer = null;
          }}>Load the new plan</button
        >
        <button
          class="btn btn-secondary"
          onclick={() => {
            kept = newer?.selected_revision_id ?? '';
            newer = null;
          }}>Keep my text here</button
        >
      </div>{/if}
    {#key context.session.id}
      <PerformancePanel
        bind:this={panel}
        initialOpen
        sessionId={context.session.id}
        revisionId={plan.selected_revision_id}
        {busy}
        onchanged={() =>
          context.session && notifySessionFlowChange(context.session.id)}
      />
    {/key}
  {:else}<p class="muted text-sm">
      Prepare a speech plan from the project overview first, then return here to
      annotate it.
    </p>{/if}
</section>
