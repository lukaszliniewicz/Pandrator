<script lang="ts">
  import { apiTimestamp } from '$lib/run-metrics';
  import { errorMessage } from '$lib/errors';
  import { page } from '$app/state';
  import { Check, Play, Square } from '@lucide/svelte';
  import { jobApi, sessionApi } from '$lib/domain-api';
  import type { AgentRun, AgentStep, SessionSource } from '$lib/api-models';
  import ChoiceDialog from '$lib/ChoiceDialog.svelte';
  import InstallTextRecognition from '$lib/InstallTextRecognition.svelte';
  import { follow, followJob } from '$lib/job-following';
  import { cleanedText, leftOutSummary } from '$lib/left-out';
  import LeftOutList from '$lib/LeftOutList.svelte';
  import SettingsPanel from '$lib/SettingsPanel.svelte';
  import { onDestroy, onMount } from 'svelte';

  const sessionId = String(page.params.id);
  let sources = $state<SessionSource[]>([]);
  let runs = $state<AgentRun[]>([]);
  let selectedSource = $state('');
  let selectedRun = $state<AgentRun | null>(null);
  let steps = $state<AgentStep[]>([]);
  let error = $state('');
  let sourceProfile = $state<string | null>(null);

  let loadError = $state('');
  let acting = $state(false);
  let cleaned = $state<ReturnType<typeof cleanedText>>(undefined);
  /** What could not be read of the source, such as scanned pages. */
  const sourceWarnings = $derived.by(() => {
    const warnings = cleaned?.metadata_json?.source_warnings;
    return Array.isArray(warnings) ? warnings.map(String) : [];
  });
  // The sentence of the server that says what is missing.
  const unread = $derived(
    [error, ...sourceWarnings].some((text) =>
      text.includes('Install Text recognition')
    )
  );
  let askingAgain = $state(false);
  let cleaningNow = $state(false);
  let watching: AbortController | undefined;
  const leaving = new AbortController();
  onDestroy(() => {
    watching?.abort();
    leaving.abort();
  });

  const STATUS_LABELS: Record<string, string> = {
    queued: 'Waiting',
    running: 'Running',
    retrying: 'Trying again',
    completed: 'Ready to accept',
    accepted: 'Accepted',
    interrupted: 'Stopped',
    failed: 'Failed'
  };
  function isRunning(run: AgentRun | null) {
    return ['queued', 'running', 'retrying'].includes(run?.status ?? '');
  }

  async function load() {
    loadError = '';
    try {
      const [sourcePayload, outputSettings] = await Promise.all([
        sessionApi.sources(sessionId),
        sessionApi.settings(sessionId, 'output')
      ]);
      const profile = String(outputSettings.context?.source_profile ?? 'none');
      if (profile === 'document') {
        sources = sourcePayload.items.filter(
          (item) => Boolean(item.artifact_id) && item.attachment.is_current
        );
        selectedSource ||= sources[0]?.artifact_id ?? '';
        runs = (await sessionApi.agentRuns(sessionId, 'source_cleaning')).items;
        await loadCleaned();
      }
      sourceProfile = profile;
    } catch (caught) {
      loadError = errorMessage(caught);
      return;
    }
    if (runs[0]) await selectRun(runs[0]);
  }

  async function loadCleaned() {
    cleaned = cleanedText((await sessionApi.workflow(sessionId)).stages);
  }

  /** Show a run, and keep up with it until it ends or another one is shown. */
  async function selectRun(run: AgentRun) {
    if (leaving.signal.aborted) return;
    watching?.abort();
    const controller = new AbortController();
    watching = controller;
    if (selectedRun?.id !== run.id) steps = [];
    selectedRun = run;
    try {
      await follow(
        async (signal) => {
          const [listed, audit] = await Promise.all([
            sessionApi.agentRuns(sessionId, 'source_cleaning', signal),
            sessionApi.agentSteps(run.id, signal)
          ]);
          const current = listed.items.find((item) => item.id === run.id);
          return {
            runs: listed.items,
            steps: audit.items,
            run: current ?? run
          };
        },
        (state) => isRunning(state.run),
        {
          signal: controller.signal,
          every: 1_500,
          onupdate: (state) => {
            runs = state.runs;
            steps = state.steps;
            selectedRun = state.run;
          }
        }
      );
    } catch (caught) {
      if (!controller.signal.aborted) error = errorMessage(caught);
    }
  }

  async function act(action: () => Promise<AgentRun | undefined>) {
    error = '';
    acting = true;
    let next: AgentRun | undefined;
    try {
      next = await action();
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      acting = false;
    }
    // After a refusal too: the run may have ended in the meantime.
    next ??= selectedRun ?? undefined;
    if (next) await selectRun(next);
  }
  /** Clean the text as the settings say: the step the overview runs too. */
  async function clean() {
    askingAgain = false;
    error = '';
    cleaningNow = true;
    try {
      const started = await sessionApi.runStage(sessionId, 'clean_source', {});
      const job = await followJob(started.id, { signal: leaving.signal });
      if (job.status === 'failed')
        error = job.error_message || 'The text could not be cleaned.';
      await loadCleaned();
    } catch (caught) {
      if (!leaving.signal.aborted) error = errorMessage(caught);
    } finally {
      cleaningNow = false;
    }
  }
  const cleanWithModel = () =>
    act(async () => {
      const settings = await sessionApi.settings(sessionId, 'source_cleaning');
      return sessionApi.createAgentRun(
        sessionId,
        selectedSource,
        settings.effective
      );
    });
  const stop = () =>
    act(async () => {
      if (selectedRun?.job_id) await jobApi.cancel(selectedRun.job_id);
      return undefined;
    });
  const accept = () =>
    act(async () => {
      if (!selectedRun) return undefined;
      const accepted = await sessionApi.acceptAgentRun(selectedRun.id);
      await loadCleaned();
      return accepted;
    });
  function warningsFor(step: AgentStep) {
    const warnings = step.output_json?.warnings;
    return Array.isArray(warnings) ? warnings.map(String) : [];
  }

  onMount(() => void load());
</script>

{#if loadError}
  <section role="alert" class="surface rounded-2xl p-6">
    <h2 class="text-xl font-semibold">Text cleaning could not be opened</h2>
    <p class="muted mt-2 max-w-2xl text-sm">{loadError}</p>
    <button onclick={load} class="action mt-4">Try again</button>
  </section>
{:else if sourceProfile === null}
  <section class="surface rounded-2xl p-6" aria-busy="true">
    <p class="muted text-sm">Loading source cleaning…</p>
  </section>
{:else if sourceProfile !== 'document'}
  <section class="surface rounded-2xl p-6">
    <h2 class="text-xl font-semibold">Cleaning is for document sources</h2>
    <p class="muted mt-2 max-w-2xl text-sm">
      Audio, video, and subtitle sources already have structured timing or media
      content, so document extraction and text-cleaning controls do not apply.
    </p>
    <a href={`/sessions/${sessionId}/sources`} class="action mt-4 inline-flex"
      >Review sources</a
    >
  </section>
{:else}<div class="space-y-5">
    <div class="flex flex-wrap items-end justify-between gap-4">
      <div>
        <h2 class="text-2xl font-semibold">Text cleaning</h2>
        <p class="muted mt-2 max-w-2xl">
          A narration leaves out what nobody reads aloud, such as the table of
          contents, publishing details and page numbers.
        </p>
      </div>
      <button
        onclick={() => (cleaned ? (askingAgain = true) : void clean())}
        disabled={!sources.length || cleaningNow || isRunning(selectedRun)}
        class="btn btn-primary"
        ><Play size={15} />
        {cleaningNow
          ? 'Cleaning the text…'
          : cleaned
            ? 'Clean the text again'
            : 'Clean the text'}</button
      >
    </div>
    {#if error}<p role="alert" class="text-sm text-[var(--danger)]">
        {error}
      </p>{/if}
    {#if !error}{#each sourceWarnings as warning (warning)}<p
          class="text-sm text-[var(--warning)]"
        >
          {warning}
        </p>{/each}{/if}
    {#if unread}<InstallTextRecognition />{/if}
    {#if cleaned}
      {@const summary = leftOutSummary(cleaned.metadata_json)}
      <section class="surface rounded-2xl p-5" aria-labelledby="left-out-title">
        <div class="mb-3 flex flex-wrap items-baseline justify-between gap-2">
          <h3 id="left-out-title" class="text-lg font-semibold">
            Left out of the narration
          </h3>
          {#if summary}<p class="muted text-sm">{summary}</p>{/if}
        </div>
        <LeftOutList
          {sessionId}
          artifactId={cleaned.id}
          onchanged={() => void loadCleaned()}
        />
      </section>
    {/if}
    <SettingsPanel
      {sessionId}
      section="source_cleaning"
      title="How the text is cleaned"
    />
    <div class="grid gap-5 lg:grid-cols-[18rem_1fr]">
      <aside class="surface rounded-2xl p-4">
        <h3 class="font-semibold">Cleaning with a language model</h3>
        <p class="muted mt-1 text-sm">
          For a text the rules cannot tidy. Nothing changes until you accept the
          result.
        </p>
        <div class="my-3 flex flex-col items-start gap-2">
          {#if sources.length > 1}<select
              bind:value={selectedSource}
              class="input"
              aria-label="Text to clean"
              >{#each sources as source}<option value={source.artifact_id}
                  >{source.display_name}</option
                >{/each}</select
            >{/if}{#if isRunning(selectedRun)}<button
              onclick={stop}
              disabled={acting}
              class="btn btn-secondary text-[var(--danger)]"
              ><Square size={15} /> Stop</button
            >{:else}<button
              onclick={cleanWithModel}
              disabled={!selectedSource || acting || cleaningNow}
              class="btn btn-secondary">Try a language model</button
            >{/if}
        </div>
        {#each runs as item}<button
            onclick={() => selectRun(item)}
            class:active={selectedRun?.id === item.id}
            class="run"
            ><strong>{STATUS_LABELS[item.status] ?? item.status}</strong><span
              >{new Date(
                apiTimestamp(item.created_at ?? '')
              ).toLocaleString()}</span
            ></button
          >{/each}
      </aside>
      <section class="surface rounded-2xl p-5">
        <div class="flex justify-between">
          <div>
            <h3 class="font-semibold">What it did</h3>
          </div>
          {#if selectedRun?.status === 'completed'}<button
              onclick={accept}
              disabled={acting}
              class="action"><Check size={14} /> Accept result</button
            >{/if}
        </div>
        {#if selectedRun?.status === 'failed'}<p
            role="alert"
            class="mt-4 text-sm text-[var(--danger)]"
          >
            This cleaning did not finish. The document is as it was; you can run
            it again.
            {selectedRun.error_message ?? ''}
            {#if /language model|provider/i.test(selectedRun.error_message ?? '')}<a
                href="/providers">Open Providers & services</a
              >{/if}
          </p>{/if}
        <div class="mt-5 space-y-3">
          {#each steps as step}<article
              class="rounded-xl border border-[var(--line)] p-4"
            >
              <div class="flex justify-between">
                <strong>{step.phase}</strong><span class="muted text-xs"
                  >{step.status}</span
                >
              </div>
              <p class="muted mt-2 text-sm">{step.summary}</p>
              {#if warningsFor(step).length}<ul
                  class="mt-3 list-disc pl-5 text-xs text-[var(--warning)]"
                >
                  {#each warningsFor(step) as warning}<li>{warning}</li>{/each}
                </ul>{/if}
            </article>{:else}{#if selectedRun?.status !== 'failed'}<p
                class="muted text-sm"
              >
                {isRunning(selectedRun)
                  ? 'The steps appear here as they are done.'
                  : runs.length
                    ? 'This run has no steps.'
                    : 'The steps of a cleaning with a language model appear here.'}
              </p>{/if}{/each}
        </div>
      </section>
    </div>
  </div>{/if}

{#if askingAgain}<ChoiceDialog
    title="Clean the text again?"
    description="The new text takes the place of the present one. What you put back stays in. Speech that was prepared from the present text has to be prepared again."
    choices={[
      { label: 'Clean again', primary: true, onselect: () => void clean() }
    ]}
    oncancel={() => (askingAgain = false)}
  />{/if}

<style>
  .action {
    display: flex;
    align-items: center;
    gap: 0.4rem;
    border: 1px solid var(--line);
    border-radius: 0.75rem;
    padding: 0.65rem 0.8rem;
    font-size: 0.8125rem;
    font-weight: 700;
  }
  .run {
    display: block;
    width: 100%;
    border-radius: 0.7rem;
    padding: 0.7rem;
    text-align: left;
  }
  .run:hover,
  .run.active {
    background: var(--accent-soft);
  }
  .run strong,
  .run span {
    display: block;
    font-size: 0.8125rem;
  }
  .run span {
    margin-top: 0.2rem;
    color: var(--muted);
    font-weight: 400;
  }
</style>
