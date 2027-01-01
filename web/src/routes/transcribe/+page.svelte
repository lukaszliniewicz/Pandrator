<script module lang="ts">
  import { remember as storeLocally, remembered } from '$lib/browser-storage';
  // An upload goes on after its page is left. Only the last one started is
  // the way back, whichever finishes last.
  let uploads = 0;
  // Its transcription, for the page that is open when the upload has ended.
  let arrived = $state<string | null>(null);
</script>

<script lang="ts">
  import { apiTimestamp } from '$lib/run-metrics';
  import { ApiError, createId, wasAnswered } from '$lib/api';
  import LanguageSelect from '$lib/LanguageSelect.svelte';
  import { sttLanguageOptions } from '$lib/stt-language-policy';
  import { onDestroy, onMount, untrack } from 'svelte';
  import { page } from '$app/state';
  import { replaceState } from '$app/navigation';
  import {
    Copy,
    Download,
    FileAudio,
    LoaderCircle,
    Trash2
  } from '@lucide/svelte';
  import QuickRecorder from '$lib/QuickRecorder.svelte';
  import QwenTranscriptionControls from '$lib/QwenTranscriptionControls.svelte';
  import TranscriptionStart from '$lib/TranscriptionStart.svelte';
  import type { TranscriptionAnswer } from '$lib/transcription-readiness-api';
  import VocalIsolationControl from '$lib/VocalIsolationControl.svelte';
  import {
    quickTranscriptionApi as api,
    type QuickTranscription,
    type TranscriptFormat
  } from '$lib/quick-transcription-api';
  import { speechRecognitionApi, diagnosticsApi } from '$lib/admin-api';
  import type { SttService, RuntimeCapabilities } from '$lib/api-models';
  import { errorMessage } from '$lib/errors';
  import ChoiceDialog from '$lib/ChoiceDialog.svelte';
  import { guardEditorNavigation } from '$lib/editor-navigation';

  import { sessionApi } from '$lib/domain-api';
  import { ACCEPT_RECORDINGS } from '$lib/source-types';
  import {
    qwenTimedLanguageProblem,
    sttLanguageProblem
  } from '$lib/stt-language-policy';

  let configuredEngine = $state('');
  let capabilities = $state<RuntimeCapabilities>({});
  // The language checks below read the capabilities, so a request waits for
  // them; when they cannot be read the server's own checks still apply.
  let capabilitiesPending = $state(true);
  let mode = $state<'upload' | 'record'>('upload');
  let file = $state<File | null>(null);
  let previewUrl = $state('');
  let recording = $state(false);
  // A recording exists only on this page until a transcription of it is done.
  let recordingWaits = $state(false);
  // The job of the file chosen now; an earlier result may still be shown.
  let submitted = $state<string | null>(null);
  let pendingLeave = $state<(() => void) | null>(null);
  let format = $state<TranscriptFormat>('txt');
  let language = $state('auto');
  let engine = $state('');
  // Saved defaults arrive after these controls are usable. Until then an
  // untouched option is '' and its control shows a "Saved default"
  // placeholder; the upload leaves it out so the server applies the saved
  // value. A late response never replaces a choice the user has made.
  let qwenModel = $state('');
  let qwenBackend = $state('');
  let vocalIsolation = $state('');
  const effectiveEngine = $derived(
    engine || configuredEngine || capabilities.stt?.default_engine || ''
  );
  const isQwen = $derived(
    ['qwen3', 'qwen3_asr', 'qwen3-asr', 'qwen'].includes(effectiveEngine)
  );
  const languageProblem = $derived(
    sttLanguageProblem(capabilities, effectiveEngine, language) ||
      (isQwen && format !== 'txt'
        ? qwenTimedLanguageProblem(capabilities, language)
        : '')
  );
  // What the server says about these choices, before anything is uploaded.
  let answer = $state<TranscriptionAnswer | null>(null);
  let checking = $state(true);
  const checkedSettings = $derived({
    stt_language: language,
    ...(engine ? { stt_engine: engine } : {}),
    ...(isQwen && qwenModel ? { qwen_asr_model: qwenModel } : {})
  });
  let services = $state<SttService[]>([]);
  let job = $state<QuickTranscription | null>(null);
  // The finished result of an earlier file, put aside for the one chosen now.
  let earlier = $state<QuickTranscription | null>(null);
  let uploading = $state(false);
  let uploadPercent = $state(0);
  let deleting = $state(false);
  let preview = $state('');
  let truncated = $state(false);
  let loadingResult = $state(false);
  let error = $state('');
  let notice = $state('');
  // A retry resends exactly what the failed attempt sent, under the same
  // key, so an upload the server committed before its response was lost
  // resolves to that job rather than a conflict or a second job. Choosing a
  // file or changing an option starts a new attempt; saved defaults arriving
  // meanwhile do not.
  let attempt: { key: string; options: Record<string, string> } | null = null;
  // Set once an upload starts, so restoring an earlier job never replaces it.
  let uploadStarted = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let destroyed = false;
  let resultGeneration = 0;
  const running = $derived(
    Boolean(
      job &&
      ['queued', 'running', 'cancel_requested', 'deleting'].includes(job.status)
    )
  );
  const busy = $derived(uploading || running || deleting);
  const unsent = $derived(
    recording ||
      uploading ||
      (recordingWaits && !(running && job?.id === submitted))
  );
  const progressPercent = $derived(Math.round((job?.progress ?? 0) * 100));

  guardEditorNavigation({
    dirty: () => unsent,
    pending: () => false,
    requestLeave: (action) => (pendingLeave = action)
  });

  function choose(source: File, recorded = false) {
    error = '';
    notice = '';
    if (!source.size || source.size > 256 * 1024 * 1024) {
      error = 'Choose a nonempty audio or video file up to 256 MiB.';
      return;
    }
    if (previewUrl) URL.revokeObjectURL(previewUrl);
    putResultAside();
    file = source;
    recordingWaits = recorded;
    submitted = null;
    previewUrl = URL.createObjectURL(source);
    attempt = null;
  }

  function putResultAside() {
    if (timer) clearTimeout(timer);
    resultGeneration += 1;
    if (job?.result_available) earlier = job;
    job = null;
    preview = '';
    loadingResult = false;
  }

  function openEarlier() {
    if (!earlier) return;
    if (previewUrl) URL.revokeObjectURL(previewUrl);
    previewUrl = '';
    file = null;
    attempt = null;
    error = '';
    notice = '';
    const opened = earlier;
    earlier = null;
    // The one shown now takes its place, and nothing of it stays on the page.
    putResultAside();
    job = opened;
    if (job.available_formats && !job.available_formats.includes(format))
      format = 'txt';
    remember(job.id);
    void refresh(job.id);
  }

  // The way back for the menu entry, which carries no address of a job.
  const LAST_JOB = 'pandrator.quick-transcription';
  const store = (id: string | null) =>
    storeLocally(LAST_JOB, id || null, 'sessionStorage');
  const stored = () => remembered(LAST_JOB, 'sessionStorage');

  function remember(id: string | null) {
    store(id);
    const url = new URL(window.location.href);
    if (id) url.searchParams.set('id', id);
    else url.searchParams.delete('id');
    replaceState(url, page.state);
  }

  async function loadResult() {
    const generation = ++resultGeneration;
    if (!job?.result_available) {
      preview = '';
      return;
    }
    const id = job.id;
    const selected = format;
    loadingResult = true;
    preview = '';
    try {
      const result = await api.preview(id, selected);
      if (destroyed || generation !== resultGeneration) return;
      preview = result.content;
      truncated = result.next_offset !== null;
    } catch (caught) {
      if (generation === resultGeneration) error = errorMessage(caught);
    } finally {
      if (generation === resultGeneration) loadingResult = false;
    }
  }

  async function refresh(id: string) {
    if (timer) clearTimeout(timer);
    try {
      const result = await api.get(id, format);
      if (destroyed || job?.id !== id) return;
      job = result;
      if (result.error) error = result.error.message;
      if (
        ['queued', 'running', 'cancel_requested', 'deleting'].includes(
          result.status
        )
      ) {
        timer = setTimeout(() => void refresh(id), 1000);
      } else if (result.result_available) {
        if (id === submitted) recordingWaits = false;
        await loadResult();
      }
    } catch (caught) {
      if (!destroyed) error = errorMessage(caught);
    }
  }

  async function transcribe() {
    if (!file || busy || recording || languageProblem) return;
    if (checking || answer?.state === 'missing') return;
    error = '';
    notice = '';
    uploading = true;
    uploadStarted = true;
    uploadPercent = 0;
    putResultAside();
    const upload = ++uploads;
    attempt ??= {
      key: createId(),
      // Options whose saved value is not known yet are left out.
      options: {
        format,
        language,
        ...(engine ? { engine } : {}),
        ...(vocalIsolation
          ? { transcription_vocal_isolation: vocalIsolation }
          : {}),
        ...(isQwen && qwenModel ? { qwen_asr_model: qwenModel } : {}),
        ...(isQwen && qwenBackend ? { compute_backend: qwenBackend } : {})
      }
    };
    try {
      const result = await api.upload(
        file,
        attempt.options,
        attempt.key,
        (percent) => {
          uploadPercent = percent;
        }
      );
      attempt = null;
      if (destroyed) {
        if (upload === uploads) {
          store(result.id);
          arrived = result.id;
        }
        return;
      }
      job = result;
      submitted = result.id;
      remember(result.id);
      await refresh(result.id);
    } catch (caught) {
      error = errorMessage(caught);
      if (wasAnswered(caught)) attempt = null;
      else error += ' Retry with the same file and options to resume safely.';
    } finally {
      uploading = false;
    }
  }

  async function cancel() {
    if (!job) return;
    error = '';
    try {
      job = await api.cancel(job.id);
      await refresh(job.id);
    } catch (caught) {
      error = errorMessage(caught);
    }
  }

  async function discard() {
    if (!job) return;
    deleting = true;
    error = '';
    try {
      await api.delete(job.id);
      if (timer) clearTimeout(timer);
      resultGeneration += 1;
      job = null;
      preview = '';
      attempt = null;
      remember(null);
      notice = 'Temporary transcription deleted.';
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      deleting = false;
    }
  }

  async function copy() {
    try {
      await navigator.clipboard.writeText(preview);
      notice = truncated ? 'Preview copied.' : 'Transcript copied.';
    } catch {
      error =
        'Clipboard access is unavailable. Select the transcript below to copy it.';
    }
  }

  function restore(id: string, addressed = false) {
    const before = job?.id;
    // A file, a recording or a transcription begun meanwhile replaces the
    // one being restored, even if its upload has already failed.
    const superseded = () =>
      destroyed ||
      uploadStarted ||
      recording ||
      file !== null ||
      job?.id !== before ||
      (!addressed && stored() !== id);
    void api
      .get(id, format)
      .then((result) => {
        if (superseded()) return;
        job = result;
        remember(id);
        void refresh(id);
      })
      .catch((caught) => {
        if (superseded()) return;
        // A result that has expired since is nothing to complain about when
        // nobody asked for it.
        if (addressed) error = errorMessage(caught);
        else if (
          caught instanceof ApiError &&
          [404, 410].includes(caught.status)
        )
          store(null);
      });
  }

  // A transcription somebody opened by its address stays on the page.
  const addressed = untrack(() => page.url.searchParams.get('id'));
  $effect(() => {
    if (!arrived) return;
    const id = arrived;
    arrived = null;
    if (!addressed) untrack(() => restore(id));
  });

  onMount(() => {
    void sessionApi
      .defaults('stt')
      .then((payload) => {
        const saved = payload.effective ?? {};
        configuredEngine = String(saved.stt_engine || '');
        qwenModel ||= String(saved.qwen_asr_model || 'qwen3_asr_0_6b');
        qwenBackend ||= String(
          saved.qwen_asr_backend || saved.stt_compute_backend || 'auto'
        );
        vocalIsolation ||= String(saved.transcription_vocal_isolation || 'off');
      })
      .catch(() => {});
    void diagnosticsApi
      .capabilities()
      .then((value) => {
        capabilities = value;
      })
      .catch(() => {})
      .finally(() => {
        capabilitiesPending = false;
      });
    void speechRecognitionApi
      .catalogue()
      .then((catalogue) => {
        services = catalogue.services;
      })
      .catch(() => {});
    const id = addressed || stored();
    if (id) restore(id, Boolean(addressed));
  });

  onDestroy(() => {
    destroyed = true;
    resultGeneration += 1;
    if (timer) clearTimeout(timer);
    if (previewUrl) URL.revokeObjectURL(previewUrl);
  });
</script>

{#if pendingLeave}<ChoiceDialog
    title={uploading ? 'Leave during the upload?' : 'Discard this recording?'}
    description={uploading
      ? 'The upload goes on while Pandrator stays open in this tab. If it fails, you have to choose the file or record again.'
      : recording
        ? 'You are still recording. If you leave now, the recording is lost.'
        : 'The recording has not been transcribed yet and exists only on this page. If you leave now, it is lost.'}
    cancelLabel="Stay here"
    oncancel={() => (pendingLeave = null)}
    choices={[
      {
        label: uploading ? 'Leave' : 'Leave and discard',
        onselect: () => {
          const leave = pendingLeave;
          pendingLeave = null;
          leave?.();
        }
      }
    ]}
  />{/if}

<div class="mx-auto max-w-5xl space-y-7">
  <header>
    <h1 class="mt-2 text-4xl font-semibold tracking-[-.04em]">
      Quick Transcribe
    </h1>
    <p class="muted mt-3 max-w-2xl">
      Turn a file or a microphone recording into text or subtitles. No project
      to create, no library to tidy up.
    </p>
  </header>
  {#if error}<div
      role="alert"
      class="rounded-xl border border-[var(--danger)] p-4 text-sm"
    >
      {error}
      {#if job}<button
          class="ml-3 underline"
          onclick={() => job && refresh(job.id)}>Check again</button
        >{/if}
    </div>{/if}
  {#if notice}<p role="status" class="text-sm text-[var(--muted)]">
      {notice}
    </p>{/if}
  <section
    class="surface rounded-2xl p-6 sm:p-8"
    aria-label="Transcription source"
  >
    <div class="mb-6 flex gap-2" role="group" aria-label="Audio source">
      <button
        class="source-mode"
        class:selected={mode === 'upload'}
        aria-pressed={mode === 'upload'}
        disabled={busy || recording}
        onclick={() => (mode = 'upload')}>Upload a file</button
      >
      <button
        class="source-mode"
        class:selected={mode === 'record'}
        aria-pressed={mode === 'record'}
        disabled={busy || recording}
        onclick={() => (mode = 'record')}>Record audio</button
      >
    </div>
    {#if mode === 'upload'}
      <label
        class="block rounded-xl border border-dashed border-[var(--line)] bg-[var(--surface-soft)] p-6"
      >
        <span class="mb-3 flex items-center gap-3 font-medium"
          ><FileAudio size={22} /> Audio or video file</span
        >
        <input
          type="file"
          aria-label="Audio or video file"
          accept={ACCEPT_RECORDINGS}
          disabled={busy}
          onchange={(event) => {
            const selected = event.currentTarget.files?.[0];
            if (selected) choose(selected);
          }}
        />
        <span class="muted mt-3 block text-xs"
          >Up to 256 MiB and 2 hours. Video is transcribed from its audio track.</span
        >
      </label>
    {:else}
      <QuickRecorder
        disabled={busy}
        onrecord={(source) => choose(source, true)}
        onbusy={(value) => (recording = value)}
      />
    {/if}
    {#if file}
      <div class="mt-5 space-y-3">
        <p class="break-words text-sm font-medium">
          {file.name}
          <span class="muted font-normal"
            >· {(file.size / 1024 / 1024).toFixed(1)} MiB</span
          >
        </p>
        <audio
          class="w-full"
          controls
          src={previewUrl}
          aria-label="Preview source recording"
        ></audio>
      </div>
    {/if}
    {#if file && job?.result_available && job.available_formats && !job.available_formats.includes('srt')}
      <button
        type="button"
        class="mt-4 text-sm font-semibold text-[var(--accent)]"
        onclick={() => {
          putResultAside();
          attempt = null;
          format = 'srt';
          notice = 'Ready for a new timed transcription.';
        }}>Prepare a timed transcription of this file</button
      >
    {/if}
    <div class="mt-6 grid gap-4 sm:grid-cols-3">
      <label class="text-sm font-semibold"
        >Output format
        <select
          class="input mt-2 w-full"
          bind:value={format}
          disabled={busy || loadingResult}
          onchange={(event) => {
            format = event.currentTarget.value as TranscriptFormat;
            // The format is part of the request, so a later Transcribe is a
            // new attempt even when this change only switches the preview.
            attempt = null;
            if (job?.result_available) void loadResult();
          }}
        >
          <option value="txt">Plain text (.txt)</option><option
            value="srt"
            disabled={Boolean(
              job?.available_formats && !job.available_formats.includes('srt')
            )}>Subtitles (.srt)</option
          ><option value="json">Structured transcript (.json)</option>
        </select>
      </label>
      {#if !isQwen}<LanguageSelect
          label="Source language"
          bind:value={language}
          options={sttLanguageOptions(
            capabilities,
            engine || 'auto',
            format !== 'txt'
          )}
          allowAuto
          allowCustom
          disabled={busy}
          onchange={() => (attempt = null)}
        />{/if}
      <label class="text-sm font-semibold"
        >Transcription service
        <select
          class="input mt-2 w-full"
          bind:value={engine}
          disabled={busy}
          onchange={() => (attempt = null)}
        >
          <option
            value=""
            disabled={Boolean(
              sttLanguageProblem(capabilities, configuredEngine, language)
            )}
            >Configured default{configuredEngine ||
            capabilities.stt?.default_engine
              ? ` (${configuredEngine || capabilities.stt?.default_engine})`
              : ''}</option
          >
          {#each [['auto', 'Automatic · Parakeet, then Qwen, then Whisper'], ['parakeet', 'Parakeet 0.6B v3'], ['whisper', 'Whisper large-v3'], ['moss', 'MOSS Diarize 0.9B'], ['qwen3', 'Qwen3 ASR · CrispASR']] as [id, label]}
            <option
              value={id}
              disabled={Boolean(sttLanguageProblem(capabilities, id, language))}
              >{label}{sttLanguageProblem(capabilities, id, language)
                ? ' · unsupported language'
                : ''}</option
            >
          {/each}
          {#each services as service}<option
              value={service.id}
              disabled={Boolean(
                sttLanguageProblem(capabilities, service.id, language)
              )}>{service.name || service.id}</option
            >{/each}
        </select>
      </label>
    </div>
    <fieldset disabled={busy} class="mt-4 space-y-3">
      {#if isQwen}
        <QwenTranscriptionControls
          bind:model={
            () => qwenModel,
            (value) => {
              qwenModel = value;
              attempt = null;
            }
          }
          bind:language={
            () => language,
            (value) => {
              language = value;
              attempt = null;
            }
          }
          bind:backend={
            () => qwenBackend,
            (value) => {
              qwenBackend = value;
              attempt = null;
            }
          }
          {capabilities}
          requireWordTimestamps={format !== 'txt'}
        />
        <p class="muted text-xs">
          Plain text prepares recognition and a JSON companion. Subtitles or a
          new structured-transcript request prepare genuine word timings and
          require an eligible alignment path. The output requirement is fixed
          when you start the job.
        </p>
      {/if}
      <VocalIsolationControl
        bind:value={
          () => vocalIsolation,
          (value) => {
            vocalIsolation = value;
            attempt = null;
          }
        }
      />
    </fieldset>
    {#if languageProblem}<p
        class="mt-3 text-sm text-[var(--danger)]"
        role="alert"
      >
        {languageProblem}
      </p>{:else if capabilitiesPending && file}<p
        class="muted mt-3 inline-flex items-center gap-2 text-sm"
        role="status"
      >
        <LoaderCircle size={15} class="animate-spin" /> Checking which languages the
        recognizers support…
      </p>{/if}
    <TranscriptionStart
      settings={checkedSettings}
      wordTimes={format !== 'txt'}
      languageSaid={Boolean(languageProblem)}
      onuse={(id) => {
        engine = id;
        attempt = null;
      }}
      privately
      bind:answer
      bind:checking
    />
    <div class="mt-6 flex flex-wrap items-center gap-4">
      <button
        class="action inline-flex items-center gap-2"
        disabled={!file ||
          busy ||
          recording ||
          capabilitiesPending ||
          checking ||
          answer?.state === 'missing' ||
          Boolean(languageProblem)}
        onclick={transcribe}
      >
        {#if uploading}<LoaderCircle size={17} class="animate-spin" /> Uploading…
          {Math.round(uploadPercent)}%{:else}Transcribe{/if}
      </button>
      <span class="muted max-w-lg text-xs"
        >Uses your configured local or cloud STT service. Results expire one
        hour after completion; working audio is removed after processing.</span
      >
    </div>
    <!-- On the page from the start, so a screen reader announces a warning
         when it arrives, whether polling brings the result or a finished
         transcription is reopened. It sits beside the engine choice, which
         is what a warning about the recording asks the reader to change. -->
    <div role="status" aria-label="Transcription warnings">
      {#if job?.result_available && job.warnings?.length}<div
          class="mt-6 rounded-xl border border-[var(--warning)] p-4 text-sm"
        >
          {#each job.warnings as warning (warning)}<p>{warning}</p>{/each}
        </div>{/if}
    </div>
  </section>
  {#if earlier && !busy && !unsent}<p class="muted text-sm">
      Your earlier transcript can be opened until {new Date(
        apiTimestamp(earlier.expires_at)
      ).toLocaleTimeString([], { timeStyle: 'short' })}.
      <button
        type="button"
        class="ml-1 font-semibold text-[var(--accent)] underline"
        onclick={openEarlier}>Open it</button
      >
    </p>{/if}
  {#if job}
    <section
      class="surface rounded-2xl p-6 sm:p-8"
      aria-label="Transcription result"
    >
      <div class="flex flex-wrap items-center justify-between gap-4">
        <h2 class="text-xl font-semibold">
          {job.result_available ? 'Your transcript' : 'Transcription'}
        </h2>
        <div class="flex items-center gap-3">
          {#if running && job.status !== 'cancel_requested'}<button
              class="text-sm underline"
              onclick={cancel}>Cancel transcription</button
            >{/if}
          <button
            class="inline-flex items-center gap-2 text-sm"
            disabled={deleting}
            onclick={discard}><Trash2 size={15} /> Delete now</button
          >
        </div>
      </div>
      {#if running}
        <div class="mt-5" role="status">
          <p class="mb-3 text-sm">
            {job.status === 'queued'
              ? 'Waiting for an available transcription worker…'
              : job.status === 'cancel_requested'
                ? 'Canceling transcription…'
                : job.progress_detail || 'Transcribing…'}
          </p>
          <progress
            class="w-full"
            max="100"
            value={progressPercent}
            aria-label="Transcription progress">{progressPercent}%</progress
          >
          <p class="muted mt-2 text-xs">
            You can leave this page. Quick Transcribe in the menu leads back to
            it.
          </p>
        </div>
      {:else if job.result_available}
        <div class="mt-5 flex flex-wrap items-center gap-4">
          <button
            class="inline-flex items-center gap-2 text-sm"
            onclick={copy}
            disabled={loadingResult}
            ><Copy size={16} />
            {truncated ? 'Copy preview' : 'Copy transcript'}</button
          >
          <a
            class="inline-flex items-center gap-2 text-sm"
            href={api.download(job.id, format)}
            download><Download size={16} /> Download .{format}</a
          >
          <span class="muted text-xs"
            >Available until {new Date(
              apiTimestamp(job.expires_at)
            ).toLocaleTimeString()}</span
          >
        </div>
        <label class="mt-5 block text-sm"
          >{truncated
            ? 'Transcript preview (download for the complete result)'
            : 'Transcript'}
          <textarea
            class="input mt-2 min-h-72 w-full font-mono text-sm leading-relaxed"
            readonly
            value={loadingResult ? 'Loading transcript…' : preview}></textarea>
        </label>
      {:else}<p class="muted mt-4 text-sm" role="status">
          {job.status === 'canceled'
            ? 'Transcription canceled. You can transcribe the selected file again.'
            : job.error?.message || `Transcription ${job.status}.`}
        </p>{/if}
    </section>
  {/if}
</div>

<style>
  .source-mode {
    padding: 0.65rem 1rem;
    border-radius: 0.7rem;
    font-size: 0.875rem;
    border: 1px solid var(--line);
  }
  .source-mode.selected {
    background: var(--accent-soft);
    border-color: var(--accent);
  }
  .action {
    background: var(--action-bg);
    color: white;
    border-radius: 0.75rem;
    padding: 0.8rem 1.5rem;
    font-weight: 600;
  }
  button:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }
  input[type='file'] {
    width: 100%;
    font-size: 0.875rem;
  }
  progress {
    accent-color: var(--accent);
  }
</style>
