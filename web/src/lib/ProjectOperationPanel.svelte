<script lang="ts">
  import { apiTimestamp } from './run-metrics';
  import { projectLinkUrl } from './project-link-context';
  import { onMount, tick, untrack } from 'svelte';
  import type {
    JobRecord,
    ProjectOperation,
    ProjectExportManifest,
    ProjectExportBundle,
    TranslationProject
  } from './api-models';
  import type { FoundOperations } from './project-operations';
  import { translationProjectApi, sessionApi } from './domain-api';
  import { ApiError, apiJson, createId, wasAnswered } from './api';
  import ProjectExportFiles from './ProjectExportFiles.svelte';
  import ProjectOperationList from './ProjectOperationList.svelte';
  import { errorMessage } from './errors';
  import { languageLabel } from './language-registry';

  let {
    project,
    selected,
    found,
    onchanged
  }: {
    project: TranslationProject;
    selected: string[];
    /** What was begun before, read together with the project. */
    found: FoundOperations;
    onchanged: () => void;
  } = $props();
  let operation = $state<ProjectOperation | null>(untrack(() => found.running));
  let listed = $derived(found.items);
  const earlier = $derived(listed.filter((item) => item.id !== operation?.id));
  let heading = $state<HTMLElement>();
  let exportKind = $state<ProjectOperation['export_kind']>('subtitles');
  let speechMode = $state<'missing' | 'all'>('missing');
  let accepted = $state<string[]>([]);
  let busy = $state(false);
  let error = $state('');
  let manifest = $state<ProjectExportManifest | null>(null);
  let bundle = $state<ProjectExportBundle | null>(null);
  const UNDER_WAY = ['queued', 'running', 'retrying', 'cancel_requested'];
  let bundleKey = '';
  let bundleTimer: ReturnType<typeof setTimeout> | undefined;
  let manifestBusy = $state(false);
  let actionKey = '';
  let timer: ReturnType<typeof setTimeout> | undefined;
  let alive = false;
  const confirmations = $derived([
    ...new Set(
      operation?.children
        .filter((child) => child.eligible)
        .flatMap((child) => child.preview?.required_confirmations ?? []) ?? []
    )
  ]);
  const canExecute = $derived(
    operation?.status === 'preview' &&
      !operation.expired &&
      operation.eligible_count > 0 &&
      confirmations.every((item) => accepted.includes(item))
  );
  const active = $derived(
    operation && ['running', 'canceling'].includes(operation.status)
  );

  function show(value: ProjectOperation) {
    if (operation?.id !== value.id) {
      manifest = null;
      bundle = null;
      bundleKey = '';
      clearTimeout(bundleTimer);
      // The one that was open goes into the list.
      if (operation) void readList();
    }
    operation = value;
    schedulePoll();
  }
  async function readList() {
    try {
      const { items } = await translationProjectApi.operations(project.id);
      if (alive) listed = items;
    } catch (caught) {
      if (alive) error = errorMessage(caught);
    }
  }
  async function open(id: string) {
    if (busy) return;
    busy = true;
    error = '';
    accepted = [];
    try {
      show(await translationProjectApi.operation(id));
      actionKey = createId();
      // The line that was pressed has left the list.
      await tick();
      heading?.focus();
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      busy = false;
    }
  }
  async function collect() {
    if (!operation || manifestBusy) return;
    const id = operation.id;
    manifestBusy = true;
    error = '';
    try {
      const result = await translationProjectApi.exportManifest(id);
      if (alive && operation?.id === id) {
        if (manifest?.manifest_digest !== result.manifest_digest) {
          bundle = null;
          bundleKey = '';
          clearTimeout(bundleTimer);
        }
        manifest = result;
      }
    } catch (caught) {
      if (alive) error = errorMessage(caught);
    } finally {
      manifestBusy = false;
    }
  }
  async function makeBundle() {
    if (!operation || !manifest?.manifest.complete || manifestBusy) return;
    const id = operation.id;
    const digest = manifest.manifest_digest;
    manifestBusy = true;
    error = '';
    try {
      const result = await translationProjectApi.exportBundle(
        id,
        digest,
        bundleKey || (bundleKey = createId())
      );
      if (
        alive &&
        operation?.id === id &&
        manifest?.manifest_digest === digest
      ) {
        bundle = result;
        if (UNDER_WAY.includes(result.status)) watchBundle(result.job_id);
      }
    } catch (caught) {
      if (alive) {
        if (
          caught instanceof ApiError &&
          [
            'bundle_job_terminal',
            'bundle_cache_invalid',
            'bundle_job_unavailable'
          ].includes(caught.code)
        )
          bundleKey = '';
        // A refusal ends it; after a lost connection the archive may be there.
        if (bundle && UNDER_WAY.includes(bundle.status) && wasAnswered(caught))
          endBundle();
        error = errorMessage(caught);
      }
    } finally {
      manifestBusy = false;
    }
  }
  /** Only the job is asked for: the archive itself is read once, when it is ready. */
  function watchBundle(jobId: string) {
    clearTimeout(bundleTimer);
    bundleTimer = setTimeout(async () => {
      let job: JobRecord | null = null;
      try {
        job = await apiJson<JobRecord>(`/jobs/${encodeURIComponent(jobId)}`);
      } catch (caught) {
        // A lost connection comes back; a job that is gone does not.
        if (caught instanceof ApiError && caught.status === 404) endBundle();
      }
      if (!alive || bundle?.job_id !== jobId) return;
      if (job && !UNDER_WAY.includes(job.status)) {
        if (job.status === 'succeeded' && !manifestBusy) {
          bundleKey = '';
          await makeBundle();
          if (
            !alive ||
            bundle?.job_id !== jobId ||
            !UNDER_WAY.includes(bundle.status)
          )
            return;
        }
        if (job.status !== 'succeeded')
          return endBundle(
            job.status === 'failed'
              ? `The ZIP could not be made. ${job.error_message ?? ''}`
              : ''
          );
      } else if (job) bundle = { ...bundle, status: job.status };
      watchBundle(jobId);
    }, 2500);
  }
  function endBundle(reason = '') {
    bundle = null;
    bundleKey = '';
    error = reason.trim();
  }
  async function cancelBundle() {
    if (!bundle) return;
    const jobId = bundle.job_id;
    try {
      const job = await sessionApi.cancelJob(jobId);
      if (bundle?.job_id === jobId) bundle = { ...bundle, status: job.status };
      if (job.status === 'canceled') endBundle();
    } catch (caught) {
      error = errorMessage(caught);
    }
  }
  function downloadManifest() {
    if (!manifest) return;
    const url = URL.createObjectURL(
      new Blob([JSON.stringify(manifest.manifest, null, 2) + '\n'], {
        type: 'application/json'
      })
    );
    const link = document.createElement('a');
    link.href = url;
    link.download = `project-${project.id}-r${manifest.manifest.project_revision}-manifest.json`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  function schedulePoll() {
    clearTimeout(timer);
    if (
      alive &&
      operation &&
      ['running', 'canceling'].includes(operation.status)
    )
      timer = setTimeout(() => void refresh(), 2500);
  }
  async function refresh() {
    if (!operation) return;
    const id = operation.id;
    try {
      const result = await translationProjectApi.operation(id);
      if (alive && operation?.id === id) {
        const finished =
          ['running', 'canceling'].includes(operation.status) &&
          !['running', 'canceling'].includes(result.status);
        show(result);
        if (finished) onchanged();
      }
    } catch (caught) {
      if (alive) {
        error = errorMessage(caught);
        schedulePoll();
      }
    }
  }
  async function preview(action: ProjectOperation['action']) {
    if (busy || !selected.length) return;
    busy = true;
    error = '';
    accepted = [];
    try {
      show(
        await translationProjectApi.previewOperation(
          project.id,
          {
            selected_branch_ids: selected,
            expected_project_revision: project.revision,
            action,
            export_kind: exportKind,
            ...(action === 'generate' ? { mode: speechMode } : {})
          },
          createId()
        )
      );
      // A lookup refused while this was on its way concerns the operation before.
      error = '';
      actionKey = createId();
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      busy = false;
    }
  }
  async function execute() {
    if (!operation || !canExecute || busy) return;
    busy = true;
    error = '';
    try {
      show(
        await translationProjectApi.executeOperation(
          operation,
          accepted,
          actionKey || (actionKey = createId())
        )
      );
      onchanged();
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      busy = false;
    }
  }
  async function cancel() {
    if (!operation || busy) return;
    busy = true;
    error = '';
    try {
      show(
        await translationProjectApi.cancelOperation(operation.id, createId())
      );
      onchanged();
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      busy = false;
    }
  }
  async function retry() {
    if (!operation || busy) return;
    busy = true;
    error = '';
    accepted = [];
    try {
      show(
        await translationProjectApi.retryOperation(
          operation.id,
          project.revision,
          createId()
        )
      );
      actionKey = createId();
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      busy = false;
    }
  }
  type Child = ProjectOperation['children'][number];
  const LOOK_BUTTONS: Record<string, string> = {
    translate: 'Translate selected',
    generate: 'Generate selected',
    export: 'Export selected'
  };
  /** What a preview would do, or how far the work is, in words. */
  function childState(child: Child) {
    if (operation?.status === 'preview' && child.eligible) return 'Ready';
    return (
      (
        {
          pending: 'Waiting',
          queued: 'Waiting',
          running: 'Running',
          canceling: 'Stopping',
          canceled: 'Cancelled',
          completed: 'Done',
          existing: 'Nothing to do',
          skipped: 'Left out',
          blocked: 'Not started',
          failed: 'Failed',
          awaiting_agent: 'Waits for the assistant'
        } as Record<string, string>
      )[child.state] ?? child.state.replaceAll('_', ' ')
    );
  }
  function blockCount(child: Child) {
    const { blocks_to_generate: due, blocks_total: total } =
      child.preview ?? {};
    if (!child.eligible || due === undefined || total === undefined) return '';
    const all = total.toLocaleString();
    return due === total
      ? `${all} speech ${total === 1 ? 'block is' : 'blocks are'} spoken.`
      : `${due.toLocaleString()} of ${all} speech blocks ${due === 1 ? 'is' : 'are'} spoken; the others have a recording.`;
  }
  /** Who gets the text of this language, by name and address. */
  function sentTo(child: Child) {
    if (!child.eligible) return '';
    const services = (child.preview?.external_services ?? []).map((service) =>
      [service.provider, service.base_url && `(${service.base_url})`]
        .filter(Boolean)
        .join(' ')
    );
    return [...new Set(services)].filter(Boolean).join(', ');
  }
  const warningsOf = (child: Child) =>
    (child.eligible ? (child.preview?.warnings ?? []) : []).filter(
      (warning) => typeof warning === 'string'
    );
  const languageCount = (count: number) =>
    count === 1 ? 'one language' : `${count} languages`;
  const title = $derived(
    operation
      ? {
          translate: 'Translation',
          generate: 'Speech',
          export: 'Export',
          refresh_outputs: 'Renewal of outputs'
        }[operation.action]
      : ''
  );
  const statusLabel = $derived(
    operation
      ? ((
          {
            preview: 'not started yet',
            running: 'running',
            canceling: 'stopping',
            canceled: 'cancelled',
            completed: 'done',
            partial: 'partly done',
            failed: 'failed'
          } as Record<string, string>
        )[operation.status] ?? operation.status)
      : ''
  );
  const startLabel = $derived(
    operation
      ? {
          translate: 'Translate into',
          generate: 'Generate speech in',
          export: 'Export',
          refresh_outputs: 'Renew the outputs of'
        }[operation.action]
      : ''
  );
  function confirmationLabel(value: string) {
    return (
      (
        {
          external_provider:
            'Allow the services named above to receive the text',
          estimated_cost_unknown:
            'Accept that the provider cost estimate is unavailable',
          destructive_rerun: 'Accept the listed replacement of current results'
        } as Record<string, string>
      )[value] ?? value.replaceAll('_', ' ')
    );
  }
  onMount(() => {
    alive = true;
    schedulePoll();
    return () => {
      alive = false;
      clearTimeout(timer);
      clearTimeout(bundleTimer);
    };
  });
</script>

<section class="surface rounded-2xl p-5">
  <h3 class="text-lg font-semibold">Selected languages</h3>
  <p class="muted mt-2 text-sm">
    {selected.length} selected. Each button shows first what it would do. Speech needs
    a reviewed speech plan that matches the translation.
  </p>
  <div class="mt-4 flex flex-wrap items-center gap-3">
    <button
      type="button"
      class="rounded-lg border border-[var(--line)] px-3 py-2 text-sm font-semibold disabled:opacity-50"
      disabled={busy || !selected.length}
      onclick={() => preview('translate')}>{LOOK_BUTTONS.translate}</button
    >
    <button
      type="button"
      class="rounded-lg border border-[var(--line)] px-3 py-2 text-sm font-semibold disabled:opacity-50"
      disabled={busy || !selected.length}
      onclick={() => preview('generate')}>{LOOK_BUTTONS.generate}</button
    >
    <label class="text-sm"
      >Speech <select class="input" bind:value={speechMode} disabled={busy}
        ><option value="missing">What is missing</option><option value="all"
          >Everything again</option
        ></select
      ></label
    >
    <label class="text-sm"
      >Export <select class="input" bind:value={exportKind} disabled={busy}
        ><option value="subtitles">Translated SRT subtitles</option><option
          value="configured">Each language's output settings</option
        ></select
      ></label
    >
    <button
      type="button"
      class="rounded-lg border border-[var(--line)] px-3 py-2 text-sm font-semibold disabled:opacity-50"
      disabled={busy || !selected.length}
      onclick={() => preview('export')}>{LOOK_BUTTONS.export}</button
    >
  </div>
  {#if error || found.error}<p
      class="mt-3 text-sm text-[var(--danger)]"
      role="alert"
    >
      {error || found.error}
    </p>{/if}
  {#if operation}
    <div class="mt-5 border-t border-[var(--line)] pt-4">
      <div class="flex flex-wrap items-center justify-between gap-3">
        <h4 class="font-semibold" bind:this={heading} tabindex="-1">
          {title}: {statusLabel}
        </h4>
        <button
          type="button"
          class="text-sm font-semibold text-[var(--accent)]"
          disabled={busy}
          onclick={refresh}>Look again</button
        >
      </div>
      {#if operation.status === 'preview'}<p class="muted mt-2 text-sm">
          {#if operation.expired}This look is too old to start from. {LOOK_BUTTONS[
              operation.action
            ]
              ? `Press “${LOOK_BUTTONS[operation.action]}” once more.`
              : 'Look at the outputs once more.'}{:else}You can start it from
            here until
            {new Date(apiTimestamp(operation.expires_at)).toLocaleTimeString(
              [],
              {
                hour: '2-digit',
                minute: '2-digit'
              }
            )}.{/if}
        </p>{/if}
      <ul class="mt-3 space-y-3">
        {#each operation.children as child (child.branch_id)}
          <li class="rounded-xl border border-[var(--line)] p-3 text-sm">
            <div class="flex flex-wrap justify-between gap-2">
              {#if child.session_id && !child.session_deleted}<a
                  class="font-semibold text-[var(--accent)]"
                  href={`/sessions/${child.session_id}`}
                  >{languageLabel(child.target_language)}</a
                >{:else}<span class="font-semibold"
                  >{languageLabel(child.target_language)}</span
                >{/if}<span>{childState(child)}</span>
            </div>
            {#if blockCount(child)}<p class="muted mt-1">
                {blockCount(child)}
              </p>{/if}
            {#if operation.status === 'preview'}
              {#if sentTo(child)}<p class="muted mt-1 break-words">
                  Sent to {sentTo(child)}.
                </p>{/if}
              {#each warningsOf(child) as warning (warning)}<p class="mt-1">
                  {warning}
                </p>{/each}
            {/if}
            {#if child.reason || child.error?.message}<p
                class={child.state === 'existing'
                  ? 'muted mt-1'
                  : 'mt-1 text-[var(--danger)]'}
              >
                {child.reason || child.error?.message}
              </p>{/if}
            {#if child.manual_resume_required}<p class="muted mt-1">
                Go on with the translation in this language's project. The parts
                that are done stay.
              </p>{/if}
            {#if typeof child.progress === 'number' && ['running', 'queued', 'canceling'].includes(child.state)}<progress
                class="mt-2 w-full"
                aria-label={`${languageLabel(child.target_language)} progress`}
                max="1"
                value={child.progress}
              ></progress>{/if}
            {#if child.result?.download_url}<a
                class="mt-2 inline-block font-semibold text-[var(--accent)]"
                href={projectLinkUrl(child.result.download_url)}
                download>Download completed output</a
              >{:else if child.retained?.result?.download_url}<a
                class="mt-2 inline-block font-semibold text-[var(--accent)]"
                href={projectLinkUrl(child.retained.result.download_url)}
                download>Download preserved output</a
              >{/if}
          </li>
        {/each}
      </ul>
      {#if operation.status === 'preview'}
        {#each confirmations as confirmation}<label
            class="mt-3 flex items-start gap-2 text-sm"
            ><input
              type="checkbox"
              bind:group={accepted}
              value={confirmation}
              disabled={busy}
            /><span>{confirmationLabel(confirmation)}</span></label
          >{/each}
        <button
          type="button"
          class="mt-4 rounded-xl bg-[var(--action-bg)] px-4 py-2 text-sm font-semibold text-white disabled:opacity-50"
          disabled={busy || !canExecute}
          onclick={execute}
          >{startLabel} {languageCount(operation.eligible_count)}</button
        >
      {:else if active}<button
          type="button"
          class="mt-4 rounded-lg border border-[var(--line)] px-3 py-2 text-sm font-semibold"
          disabled={busy || operation.status === 'canceling'}
          onclick={cancel}>Stop what is not done</button
        >
        <p class="muted mt-2 text-xs">
          What is done stays. A translation that an assistant is working on may
          have to be stopped in its own project.
        </p>
      {:else if ['partial', 'failed', 'canceled'].includes(operation.status)}<button
          type="button"
          class="mt-4 rounded-lg border border-[var(--line)] px-3 py-2 text-sm font-semibold"
          disabled={busy}
          onclick={retry}>Try the others again</button
        >{/if}
      {#if operation.action === 'export' && operation.status !== 'preview'}
        <div class="mt-5 border-t border-[var(--line)] pt-4">
          <h4 class="font-semibold">Collect outputs</h4>
          <p class="muted mt-1 text-sm">
            Verify completed exports, download their manifest, or collect every
            selected language into one ZIP.
          </p>
          <button
            type="button"
            class="mt-3 rounded-lg border border-[var(--line)] px-3 py-2 text-sm font-semibold"
            disabled={manifestBusy}
            onclick={collect}>Refresh export manifest</button
          >
          {#if manifest}
            <p class="mt-2 text-sm" aria-live="polite">
              {manifest.manifest.complete
                ? 'Every selected export is verified.'
                : 'Some selected exports are incomplete. Complete or retry them before creating a ZIP.'}
            </p>
            <ul class="mt-3 space-y-2 text-sm">
              {#each manifest.manifest.languages as language (language.branch_id)}<li
                >
                  <strong>{languageLabel(language.language)}</strong
                  >{#if language.reason}<p class="text-[var(--danger)]">
                      {language.reason}
                    </p>{/if}
                  {#each language.artifacts as file (file.artifact_id)}<a
                      class="mt-1 block break-all text-[var(--accent)]"
                      href={projectLinkUrl(
                        `/api/v1/artifacts/${file.artifact_id}/content`
                      )}
                      download={file.filename}>{file.filename}</a
                    >{/each}
                </li>{/each}
            </ul>
            <div class="mt-3 flex flex-wrap gap-3">
              <button
                type="button"
                class="rounded-lg border border-[var(--line)] px-3 py-2 text-sm font-semibold"
                onclick={downloadManifest}>Download manifest</button
              >
              <button
                type="button"
                class="rounded-lg border border-[var(--line)] px-3 py-2 text-sm font-semibold"
                disabled={manifestBusy ||
                  !manifest.manifest.complete ||
                  (!!bundle && UNDER_WAY.includes(bundle.status))}
                onclick={makeBundle}>Prepare ZIP</button
              >
              {#if bundle?.status === 'ready' && bundle.content_url}<a
                  class="rounded-lg bg-[var(--action-bg)] px-3 py-2 text-sm font-semibold text-white"
                  href={projectLinkUrl(bundle.content_url)}
                  download>Download ZIP</a
                >{:else if bundle && UNDER_WAY.includes(bundle.status)}<span
                  class="muted self-center text-sm"
                  aria-live="polite"
                  >ZIP {bundle.status.replaceAll('_', ' ')}</span
                ><button
                  type="button"
                  class="text-sm font-semibold text-[var(--accent)]"
                  disabled={bundle.status === 'cancel_requested'}
                  onclick={cancelBundle}>Cancel ZIP preparation</button
                >{/if}
            </div>
          {/if}
        </div>
      {/if}
    </div>
  {/if}
  <ProjectOperationList items={earlier} onopen={open} />
  <ProjectExportFiles
    projectId={project.id}
    made={bundle?.status === 'ready' ? bundle.artifact_id : null}
    ondelete={(id) => {
      if (bundle?.artifact_id === id) endBundle();
    }}
  />
</section>
