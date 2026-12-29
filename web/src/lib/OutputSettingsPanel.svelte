<script lang="ts">
  import { withEdits } from './settings-changes';
  import { projectLinkUrl } from './project-link-context';
  import { errorMessage } from './errors';
  import {
    ImagePlus,
    LoaderCircle,
    Play,
    RotateCcw,
    Save,
    Square,
    Trash2
  } from '@lucide/svelte';
  import { appApi, artifactApi, jobApi, sessionApi } from './domain-api';
  import { ApiError, type ApiSchema } from './api';
  import type {
    ArtifactRecord,
    RuntimeCapabilities,
    SessionRecord,
    SettingsPayload
  } from './api-models';
  import ArtifactPreview from './ArtifactPreview.svelte';
  import BookOutputSettings from './BookOutputSettings.svelte';
  import ChoiceDialog from './ChoiceDialog.svelte';
  import { artifactFilename } from './artifact-display';
  import { onDestroy } from 'svelte';
  import { appState } from './app-state.svelte';
  import { SINGLE_WORK_OUTPUT_KEYS } from './settings-fields';
  import { subtitleSelectionIssue, type ExportProfile } from './export-intent';

  type SavedOutputProfile = ExportProfile;
  type Props = {
    sessionId: string;
    generationRunId?: string;
    audioVersionSide?: 'before' | 'after';
    onSaveForExportReady?: (save: () => Promise<SavedOutputProfile>) => void;
    /** The settings could not be read; `again` tries once more. */
    onloadfailed?: (reason: string, again: () => void) => void;
    onpersisted?: (payload: SettingsPayload) => void | Promise<void>;
    onExportProfileChanged?: (profile: ExportProfile) => void;
  };
  let {
    sessionId,
    generationRunId = '',
    audioVersionSide = 'after',
    onSaveForExportReady,
    onloadfailed,
    onpersisted,
    onExportProfileChanged
  }: Props = $props();
  let settings = $state<SettingsPayload | null>(null);
  let audioSettings = $state<SettingsPayload | null>(null);
  let session = $state<SessionRecord | null>(null);
  const canManageDefaults = $derived(
    appState.canManageWorkspace(session?.workspace_id)
  );
  let capabilities = $state<RuntimeCapabilities>({});
  let draft = $state<Record<string, unknown>>({});
  let audioDraft = $state<Record<string, unknown>>({});
  let images = $state<ArtifactRecord[]>([]);
  let preview = $state<ArtifactRecord | null>(null);
  let previewBusy = $state(false);
  let previewJobId = $state('');
  let previewStartSeconds = $state<number | undefined>(undefined);
  let previewAttempt = 0;
  let previewController: AbortController | undefined;
  let busy = $state(false);
  let confirmRevert = $state(false);
  let message = $state('');
  let error = $state('');

  const audiobookWorkspace = $derived(session?.workflow_kind === 'audiobook');
  const subtitleWorkspace = $derived(session?.workflow_kind === 'subtitles');
  const context = $derived(
    settings?.context && typeof settings.context === 'object'
      ? (settings.context as Record<string, unknown>)
      : {}
  );
  const sourceProfile = $derived(String(context.source_profile ?? 'none'));
  const hasSourceVideo = $derived(Boolean(context.has_source_video));
  const hasSourceAudio = $derived(Boolean(context.has_source_audio));
  const coverId = $derived(
    String(
      Object.prototype.hasOwnProperty.call(draft, 'cover_artifact_id')
        ? (draft.cover_artifact_id ?? '')
        : (settings?.effective?.cover_artifact_id ?? '')
    )
  );
  const selectedCover = $derived(images.find((item) => item.id === coverId));
  const burnVideoEncoders = $derived(
    Array.isArray(capabilities?.ffmpeg?.burn_video_encoders) &&
      capabilities.ffmpeg.burn_video_encoders.length
      ? capabilities.ffmpeg.burn_video_encoders
      : [
          {
            id: 'libx264',
            label: 'H.264 software (most compatible)',
            hardware: false,
            codec: 'h264'
          }
        ]
  );
  const value = (key: string, fallback: unknown = '') =>
    Object.prototype.hasOwnProperty.call(draft, key)
      ? draft[key]
      : (settings?.effective?.[key] ?? fallback);
  const audioValue = (key: string, fallback: unknown = '') =>
    Object.prototype.hasOwnProperty.call(audioDraft, key)
      ? audioDraft[key]
      : (audioSettings?.effective?.[key] ?? fallback);
  /** A value the book itself gives, until somebody writes another one. */
  const fromBook = (key: string) =>
    !Object.prototype.hasOwnProperty.call(draft, key) &&
    settings?.origins?.[key] === 'from the EPUB';
  const set = (key: string, next: unknown) =>
    (draft = { ...draft, [key]: next });
  const setAudio = (key: string, next: unknown) =>
    (audioDraft = { ...audioDraft, [key]: next });
  /**
   * Take a level when it is complete. While somebody types -18, the field reads
   * as empty after the minus sign, and taking that as a value would write over
   * the sign. Some browsers report such a partial value as a change already.
   */
  function commitLevel(event: Event, key: string) {
    const field = event.currentTarget as HTMLInputElement;
    const typed = field.valueAsNumber;
    if (Number.isNaN(typed)) return;
    set(key, Math.min(Number(field.max), Math.max(Number(field.min), typed)));
    field.value = String(value(key));
  }
  /** An emptied field goes back to the level that is stored. */
  function restoreLevel(event: Event, key: string) {
    const field = event.currentTarget as HTMLInputElement;
    if (field.value === '') field.value = String(value(key));
  }
  const exportMode = $derived(
    String(value('export_mode', subtitleWorkspace ? 'subtitles' : 'media'))
  );
  const mediaOutput = $derived(['media', 'audio'].includes(exportMode));
  const rendersVideo = $derived(exportMode === 'media' && hasSourceVideo);
  const audioMode = $derived(
    String(value('audio_mode', hasSourceAudio ? 'mixed' : 'dubbing_only'))
  );
  const subtitleMode = $derived(String(value('subtitle_mode', 'none')));
  const checkCurrentSubtitles = $derived(
    !audiobookWorkspace &&
      String(value('subtitle_text_source', 'current')) === 'current'
  );
  const unavailableSource = $derived(
    checkCurrentSubtitles && Boolean(subtitleSelectionIssue(context, 'source'))
  );
  const unavailableTranslation = $derived(
    checkCurrentSubtitles &&
      Boolean(subtitleSelectionIssue(context, 'translation'))
  );
  const subtitleChoiceIssue = $derived(
    checkCurrentSubtitles &&
      (['subtitles', 'text'].includes(exportMode) ||
        (rendersVideo && subtitleMode !== 'none'))
      ? subtitleSelectionIssue(context, value('subtitle_selection', 'auto'))
      : ''
  );
  const videoTranscode = $derived(Boolean(value('video_transcode', false)));
  const outputFormat = $derived(String(value('format', 'wav')).toLowerCase());
  const formatUsesBitrate = (format: unknown) =>
    ['aac', 'm4b', 'mp3', 'opus'].includes(String(format ?? '').toLowerCase());

  const sharedSubtitleKeys = [
    'export_mode',
    'subtitle_selection',
    'subtitle_text_source',
    'subtitle_format',
    'language'
  ];
  const videoKeys = [
    'audio_mode',
    'subtitle_mode',
    'video_transcode',
    'burn_video_encoder',
    'burn_video_resolution',
    'burn_video_quality',
    'burn_video_speed',
    'burn_audio_codec',
    'burn_audio_bitrate'
  ];
  const mixKeys = [
    'mix_source_gain_db',
    'mix_voice_gain_db',
    'mix_voice_lufs',
    'mix_ducking',
    'mix_attack_ms',
    'mix_release_ms'
  ];
  const audioSyncKeys = [
    'synchronization_delay_ms',
    'synchronization_speed',
    'synchronization_sentence_gap_ms',
    'synchronization_min_block_gap_ms'
  ];
  function applicableOutputKeys(mode = exportMode) {
    if (audiobookWorkspace)
      return new Set([
        'format',
        'bitrate',
        'language',
        'title',
        'artist',
        'album',
        'genre',
        'cover_artifact_id',
        'include_sounds',
        'export_mode',
        'subtitle_format',
        ...Object.keys(settings?.effective ?? {}).filter((key) =>
          key.startsWith('book_')
        )
      ]);
    if (subtitleWorkspace) return new Set(sharedSubtitleKeys);
    const keys = new Set([...sharedSubtitleKeys, 'include_sounds']);
    if (hasSourceAudio) {
      keys.add('audio_mode');
      for (const key of mixKeys) keys.add(key);
    }
    if (hasSourceVideo && mode === 'media') {
      for (const key of videoKeys) keys.add(key);
    } else {
      keys.add('format');
      keys.add('bitrate');
    }
    if (mode === 'audio') keys.add('audio_match_source_duration');
    return keys;
  }

  function sanitizeOutput(source: Record<string, unknown>) {
    const allowed = applicableOutputKeys(
      String(source.export_mode ?? exportMode)
    );
    const selectedFormat = source.format ?? value('format', 'wav');
    return Object.fromEntries(
      Object.entries(source).filter(
        ([key]) =>
          allowed.has(key) &&
          (key !== 'bitrate' || formatUsesBitrate(selectedFormat))
      )
    );
  }

  function sanitizeAudio(source: Record<string, unknown>) {
    return Object.fromEntries(
      Object.entries(source).filter(([key]) => audioSyncKeys.includes(key))
    );
  }

  // The project's stored settings without the ones named. What this panel does
  // not show (silences, fades, checks) must stay when the shown ones go.
  function without(stored: SettingsPayload | null, keys: Iterable<string>) {
    const rest = { ...(stored?.override ?? {}) };
    for (const key of keys) delete rest[key];
    return rest;
  }

  $effect(() => {
    if (!settings || !audioSettings) return;
    onExportProfileChanged?.({
      output: { ...(settings.effective ?? {}), ...sanitizeOutput(draft) },
      audio: {
        ...(audioSettings.effective ?? {}),
        ...sanitizeAudio(audioDraft)
      }
    });
  });

  // By their role, so that hundreds of recordings cannot push them off the page.
  async function loadCovers() {
    const lists = await Promise.all(
      ['cover', 'epub_cover'].map((role) =>
        artifactApi.list({ sessionId, role, limit: 500 })
      )
    );
    return lists
      .flatMap((covers) => covers.items)
      .filter((item) => item.state === 'current');
  }

  const coverName = (item: ArtifactRecord) =>
    item.role === 'epub_cover' ? 'Cover from the EPUB' : artifactFilename(item);

  let opened = '';
  const contents = () => JSON.stringify([draft, audioDraft]);
  /** Whether something was changed here and not saved. */
  export function changed() {
    return Boolean(opened) && contents() !== opened;
  }

  async function load() {
    [session, settings, audioSettings, images, capabilities] =
      await Promise.all([
        sessionApi.get(sessionId),
        sessionApi.settings(sessionId, 'output'),
        sessionApi.settings(sessionId, 'audio'),
        loadCovers(),
        appApi.capabilities().catch(() => ({}))
      ]);
    draft = sanitizeOutput({ ...settings.override });
    audioDraft = sanitizeAudio({ ...audioSettings.override });
    if (
      session.workflow_kind === 'subtitles' &&
      !['subtitles', 'text'].includes(String(value('export_mode', 'subtitles')))
    )
      draft = { ...draft, export_mode: 'subtitles' };
    opened = contents();
    onSaveForExportReady?.(saveForExport);
  }

  /**
   * Another tab or an assistant saved these settings. What was changed here is
   * put on top of the new values, so that the next press saves both.
   */
  async function reloadUnderDraft(
    nextDraft: Record<string, unknown>,
    nextAudioDraft: Record<string, unknown>,
    caught: unknown
  ) {
    const [before, beforeAudio] = JSON.parse(opened) as [
      Record<string, unknown>,
      Record<string, unknown>
    ];
    try {
      await load();
    } catch {
      return caught;
    }
    draft = withEdits(draft, before, nextDraft);
    audioDraft = withEdits(audioDraft, beforeAudio, nextAudioDraft);
    return new Error(
      'These settings were changed elsewhere in the meantime. The new values are shown with your changes. Look at them and try again.'
    );
  }

  async function save(
    nextDraft = draft,
    nextAudioDraft = audioDraft,
    rethrow = false
  ): Promise<SavedOutputProfile | null> {
    busy = true;
    error = '';
    message = '';
    try {
      const cleanedOutput = sanitizeOutput(nextDraft);
      const cleanedAudio = sanitizeAudio(nextAudioDraft);
      settings = await sessionApi.patchSettings(
        sessionId,
        'output',
        settings!.revision,
        cleanedOutput
      );
      if (!audiobookWorkspace && !subtitleWorkspace) {
        audioSettings = await sessionApi.patchSettings(
          sessionId,
          'audio',
          audioSettings!.revision,
          cleanedAudio
        );
      }
      draft = sanitizeOutput({ ...settings.override });
      audioDraft = sanitizeAudio({ ...audioSettings!.override });
      opened = contents();
      message = 'Output settings saved for this project.';
      await onpersisted?.(settings);
      return {
        // Some API responses omit freshly saved overrides from `effective`.
        // The export decision must still use the values the user just submitted.
        output: { ...(settings.effective ?? {}), ...cleanedOutput },
        audio: { ...(audioSettings!.effective ?? {}), ...cleanedAudio }
      };
    } catch (caught) {
      const reason =
        caught instanceof ApiError && caught.code === 'revision_conflict'
          ? await reloadUnderDraft(nextDraft, nextAudioDraft, caught)
          : caught;
      error = errorMessage(reason);
      if (rethrow) throw reason;
      return null;
    } finally {
      busy = false;
    }
  }

  async function revertToDefaults() {
    confirmRevert = false;
    busy = true;
    error = '';
    message = '';
    try {
      settings = await sessionApi.saveSettings(
        sessionId,
        'output',
        settings!.revision,
        without(settings, applicableOutputKeys())
      );
      draft = sanitizeOutput({ ...settings.override });
      if (!audiobookWorkspace && !subtitleWorkspace) {
        audioSettings = await sessionApi.saveSettings(
          sessionId,
          'audio',
          audioSettings!.revision,
          without(audioSettings, audioSyncKeys)
        );
        audioDraft = sanitizeAudio({ ...audioSettings.override });
      }
      opened = contents();
      message = 'Reverted to the default output settings.';
      await onpersisted?.(settings);
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      busy = false;
    }
  }

  export async function saveForExport(): Promise<SavedOutputProfile> {
    if (!settings || !audioSettings)
      throw new Error('Output settings are still loading. Please try again.');
    const saved = await save(draft, audioDraft, true);
    if (!saved) throw new Error('Output settings could not be saved.');
    return saved;
  }

  function waitForPreviewPoll(signal: AbortSignal) {
    return new Promise<void>((resolve, reject) => {
      if (signal.aborted) {
        reject(new DOMException('Aborted', 'AbortError'));
        return;
      }
      const timer = window.setTimeout(() => {
        signal.removeEventListener('abort', abort);
        resolve();
      }, 500);
      const abort = () => {
        window.clearTimeout(timer);
        reject(new DOMException('Aborted', 'AbortError'));
      };
      signal.addEventListener('abort', abort, { once: true });
    });
  }

  async function previewMix() {
    if (!generationRunId || previewBusy) return;
    const attempt = ++previewAttempt;
    previewController?.abort();
    const controller = new AbortController();
    previewController = controller;
    previewBusy = true;
    previewJobId = '';
    error = '';
    message = 'Preparing a 12-second soundtrack mix preview…';
    try {
      const ducking = String(
        value('mix_ducking', 'strong')
      ) as ApiSchema<'OutputMixPreviewRequest'>['mix_ducking'];
      const job = await sessionApi.previewOutputMix(
        sessionId,
        {
          generation_run_id: generationRunId,
          audio_version_side: audioVersionSide,
          start_seconds:
            previewStartSeconds == null
              ? null
              : Math.max(0, Number(previewStartSeconds) || 0),
          duration_seconds: 12,
          mix_source_gain_db: Number(value('mix_source_gain_db', 0)),
          mix_voice_gain_db: Number(value('mix_voice_gain_db', 0)),
          mix_voice_lufs: Number(value('mix_voice_lufs', -16)),
          mix_ducking: ducking,
          mix_attack_ms: Math.round(Number(value('mix_attack_ms', 25))),
          mix_release_ms: Math.round(Number(value('mix_release_ms', 350)))
        },
        controller.signal
      );
      if (attempt !== previewAttempt) {
        await jobApi.cancel(job.id).catch(() => null);
        return;
      }
      previewJobId = job.id;
      let completed = job;
      for (let poll = 0; poll < 240; poll += 1) {
        if (attempt !== previewAttempt) return;
        if (completed.status === 'succeeded') break;
        if (['failed', 'canceled', 'abandoned'].includes(completed.status))
          throw new Error(
            completed.error_message ||
              (completed.status === 'canceled'
                ? 'Soundtrack mix preview was canceled.'
                : 'Soundtrack mix preview failed.')
          );
        await waitForPreviewPoll(controller.signal);
        completed = await jobApi.get(job.id, controller.signal);
      }
      if (completed.status !== 'succeeded')
        throw new Error(
          'The soundtrack mix preview is taking longer than expected.'
        );
      const artifactId = String(completed.result_json?.artifact_id ?? '');
      if (!artifactId)
        throw new Error('The completed preview did not return an audio file.');
      const returnedArtifact = completed.result_json?.artifact;
      let artifact =
        returnedArtifact &&
        typeof returnedArtifact === 'object' &&
        String((returnedArtifact as Record<string, unknown>).id ?? '') ===
          artifactId
          ? (returnedArtifact as ArtifactRecord)
          : null;
      if (!artifact) {
        const artifactPayload = await artifactApi.list({
          sessionId,
          limit: 100
        });
        artifact =
          artifactPayload.items.find((item) => item.id === artifactId) ?? null;
      }
      if (!artifact) throw new Error('The preview audio could not be loaded.');
      if (attempt !== previewAttempt) return;
      preview = artifact;
      const previewStart = Number(
        completed.result_json?.start_seconds ?? previewStartSeconds ?? 0
      ).toFixed(1);
      message = `${completed.result_json?.automatic_start ? 'The first voiceover was found automatically. ' : ''}Preview ready from ${previewStart} seconds; it used the current controls without saving them.`;
    } catch (caught) {
      if (attempt === previewAttempt && !controller.signal.aborted)
        error = errorMessage(caught);
    } finally {
      if (attempt === previewAttempt) {
        previewBusy = false;
        previewJobId = '';
      }
      if (previewController === controller) previewController = undefined;
    }
  }

  async function cancelMixPreview() {
    const jobId = previewJobId;
    previewAttempt += 1;
    previewController?.abort();
    previewController = undefined;
    previewBusy = false;
    previewJobId = '';
    error = '';
    message = 'Preview stopped.';
    if (!jobId) return;
    try {
      await jobApi.cancel(jobId);
    } catch (caught) {
      error = errorMessage(caught);
    }
  }

  onDestroy(() => {
    previewAttempt += 1;
    previewController?.abort();
    previewController = undefined;
  });

  async function saveAsDefaults() {
    if (!canManageDefaults) return;
    busy = true;
    error = '';
    message = '';
    try {
      const entries = Object.entries(sanitizeOutput(draft));
      const ofThisWork = ([key]: [string, unknown]) =>
        SINGLE_WORK_OUTPUT_KEYS.includes(key);
      const promoted = Object.fromEntries(
        entries.filter((entry) => !ofThisWork(entry))
      );
      const defaults = await sessionApi.defaults('output', { sessionId });
      if (!defaults.can_manage || !defaults.workspace_id)
        throw new Error('Workspace managers can change these defaults.');
      await sessionApi.saveDefaults(
        'output',
        defaults.revision,
        {
          ...(defaults.value ?? {}),
          ...promoted
        },
        defaults.workspace_id
      );
      if (!audiobookWorkspace && !subtitleWorkspace) {
        const audioDefaults = await sessionApi.defaults('audio', { sessionId });
        await sessionApi.saveDefaults(
          'audio',
          audioDefaults.revision,
          {
            ...(audioDefaults.value ?? {}),
            ...sanitizeAudio(audioDraft)
          },
          audioDefaults.workspace_id
        );
      }
      const retained = {
        ...without(settings, Object.keys(promoted)),
        ...Object.fromEntries(entries.filter(ofThisWork))
      };
      settings = await sessionApi.saveSettings(
        sessionId,
        'output',
        settings!.revision,
        retained
      );
      if (!audiobookWorkspace && !subtitleWorkspace) {
        audioSettings = await sessionApi.saveSettings(
          sessionId,
          'audio',
          audioSettings!.revision,
          without(audioSettings, Object.keys(sanitizeAudio(audioDraft)))
        );
      }
      draft = sanitizeOutput({ ...settings.override });
      audioDraft = sanitizeAudio({ ...audioSettings!.override });
      opened = contents();
      message = audiobookWorkspace
        ? 'Saved as workspace defaults. The title, album and cover stay with this book.'
        : 'Saved as workspace defaults for compatible outputs.';
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      busy = false;
    }
  }

  async function uploadCover(event: Event) {
    const input = event.currentTarget as HTMLInputElement;
    const file = input.files?.[0];
    if (!file) return;
    busy = true;
    error = '';
    message = 'Uploading cover artwork…';
    try {
      const result = await artifactApi.upload(file, sessionId, 'cover');
      images = await loadCovers();
      const next = { ...draft, cover_artifact_id: result.artifact_id };
      draft = next;
      await save(next, audioDraft);
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      busy = false;
      input.value = '';
    }
  }

  const sourceDescription = $derived(
    sourceProfile === 'video'
      ? 'Video source: final media can preserve, replace, or mix its original soundtrack.'
      : sourceProfile === 'audio'
        ? 'Audio source: export the source, generated voiceover, or a controlled mix.'
        : sourceProfile === 'subtitles'
          ? 'Subtitle source: media output is standalone generated voiceover audio.'
          : sourceProfile === 'document'
            ? 'Document source: media output is standalone generated voiceover audio.'
            : 'No current source is attached; generated audio and document exports remain available.'
  );

  function open() {
    error = '';
    load().catch((caught) => {
      error = errorMessage(caught);
      onloadfailed?.(error, open);
    });
  }
  open();
</script>

{#snippet bookOrigin(key: string)}
  {#if fromBook(key)}<span class="muted mt-1 block text-xs font-normal"
      >From the EPUB</span
    >{/if}
{/snippet}

{#if confirmRevert}<ChoiceDialog
    title="Go back to the default output settings?"
    description="Everything set on this page for this project goes back to the defaults. You cannot undo this."
    oncancel={() => (confirmRevert = false)}
    choices={[
      { label: 'Revert to defaults', primary: true, onselect: revertToDefaults }
    ]}
  />{/if}

<section class="surface rounded-2xl p-5">
  <div class="flex flex-wrap items-start justify-between gap-4">
    <div>
      <h2 class="mt-1 text-xl font-semibold">
        {audiobookWorkspace
          ? 'Audiobook export and presentation'
          : subtitleWorkspace
            ? 'Subtitle files'
            : hasSourceVideo
              ? 'Video soundtrack, subtitles, and mix'
              : 'Voiceover audio and documents'}
      </h2>
      <p class="muted mt-2 text-sm">
        {audiobookWorkspace
          ? 'Export narration, a video book, or timed text from the selected audio version.'
          : subtitleWorkspace
            ? 'Choose SRT, WebVTT, or a plain-text transcript.'
            : sourceDescription}
      </p>
    </div>
    <div class="flex flex-wrap gap-2">
      <button
        title="Replace this project’s output settings with the defaults."
        onclick={() => (confirmRevert = true)}
        disabled={busy ||
          (!Object.keys(draft).length && !Object.keys(audioDraft).length)}
        class="tool"><RotateCcw size={15} /> Revert to defaults</button
      ><button
        title={canManageDefaults
          ? 'Use these settings as workspace defaults for compatible projects.'
          : 'Workspace managers can change shared defaults.'}
        onclick={saveAsDefaults}
        disabled={!canManageDefaults ||
          busy ||
          (!Object.keys(draft).length && !Object.keys(audioDraft).length)}
        class="tool"><Save size={15} /> Save as defaults</button
      ><button
        onclick={() => save()}
        disabled={busy}
        class="tool primary"
        title="Save these output settings for this project. Create export then renders the selected audio version."
        ><Save size={15} /> {busy ? 'Saving…' : 'Save settings'}</button
      >
    </div>
  </div>
  {#if error}<p
      class="mt-4 rounded-xl bg-[var(--danger-soft)] p-3 text-sm text-[var(--danger)]"
    >
      {error}
    </p>{/if}{#if message}<p
      class="mt-4 rounded-xl bg-[var(--accent-soft)] p-3 text-sm"
    >
      {message}
    </p>{/if}
  {#if settings}
    {#if !audiobookWorkspace && (['subtitles', 'text'].includes(exportMode) || (rendersVideo && subtitleMode !== 'none'))}
      <div class="mt-5 max-w-xl">
        <label
          >Subtitle text<select
            class="input mt-1.5 w-full"
            value={String(value('subtitle_text_source', 'current'))}
            onchange={(event) =>
              set('subtitle_text_source', event.currentTarget.value)}
            aria-describedby="subtitle-text-help"
          >
            <option value="current">Current display text</option>
            <option value="selected_artifact">Selected subtitle revision</option
            >
            <option value="generation_run" disabled={!generationRunId}
              >Historical text from selected audio version</option
            >
          </select></label
        >
        <p id="subtitle-text-help" class="muted mt-2 text-xs">
          Current display text applies your latest display edits to the matching
          subtitle track. Selected subtitle revision keeps the chosen caption
          file, including display-only labels. Historical text uses the wording
          saved with the selected Audio version. Recorded speech stays
          unchanged.
        </p>
        <p class="muted mt-2 text-sm">
          Characters per line, lines and times of a subtitle are set under
          <a
            class="font-semibold text-[var(--accent)]"
            href={`/sessions/${sessionId}/text`}>Subtitle composition</a
          >.
        </p>
      </div>
    {/if}
    {#if !subtitleWorkspace && exportMode !== 'text'}
      <label class="mt-5 flex items-center gap-2 text-sm">
        <input
          type="checkbox"
          checked={Boolean(value('include_sounds', true))}
          onchange={(event) =>
            set('include_sounds', event.currentTarget.checked)}
        />
        Include project sound effects
      </label>
      <p class="muted mt-1 text-xs">
        Review pending sound placements before creating an export.
      </p>
    {/if}
    {#if subtitleWorkspace}
      <div class="mt-6 grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
        <label
          >Export target<select
            value={exportMode}
            onchange={(event) => set('export_mode', event.currentTarget.value)}
            class="input mt-1.5 w-full"
            ><option value="subtitles">Subtitle file</option><option
              value="text">Concatenated text</option
            ></select
          ></label
        >
        {#if exportMode === 'subtitles'}<label
            >Subtitle format<select
              value={String(value('subtitle_format', 'srt'))}
              onchange={(event) =>
                set('subtitle_format', event.currentTarget.value)}
              class="input mt-1.5 w-full"
              ><option value="srt">SubRip (.srt)</option><option value="vtt"
                >WebVTT (.vtt)</option
              ></select
            ></label
          >{/if}
        <label
          >Subtitle document<select
            value={String(value('subtitle_selection', 'source'))}
            onchange={(event) =>
              set('subtitle_selection', event.currentTarget.value)}
            class="input mt-1.5 w-full"
            ><option value="auto">Automatic (available documents)</option
            ><option value="source" disabled={unavailableSource}
              >Source / corrected</option
            ><option value="translation" disabled={unavailableTranslation}
              >Translation</option
            ><option
              value="dual"
              disabled={unavailableSource || unavailableTranslation}
              >Source and translation</option
            ></select
          >{#if subtitleChoiceIssue}<small
              class="mt-2 block text-[var(--warning)]"
              >{subtitleChoiceIssue}</small
            >{/if}
        </label>
        <label
          >Language identifier<input
            value={String(value('language', ''))}
            oninput={(event) => set('language', event.currentTarget.value)}
            placeholder="en"
            class="input mt-1.5 w-full"
          /></label
        >
      </div>
    {:else if audiobookWorkspace}
      <BookOutputSettings
        {sessionId}
        {generationRunId}
        {audioVersionSide}
        settings={{ ...settings?.effective, ...draft }}
        onChange={set}
      />
      <div
        class={`mt-6 grid gap-5 ${['media', 'audio'].includes(exportMode) ? 'xl:grid-cols-[1fr_18rem]' : ''}`}
      >
        <div class="grid content-start gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {#if ['media', 'audio'].includes(exportMode)}
            <label
              >Format<select
                value={String(value('format', 'wav'))}
                onchange={(event) => set('format', event.currentTarget.value)}
                class="input mt-1.5 w-full"
                ><option value="m4b">M4B audiobook</option><option value="mp3"
                  >MP3</option
                ><option value="opus">Opus</option><option value="flac"
                  >FLAC</option
                ><option value="wav">PCM WAV</option></select
              ></label
            >
            {#if formatUsesBitrate(outputFormat)}<label
                >Bitrate<input
                  value={String(value('bitrate', '192k'))}
                  oninput={(event) => set('bitrate', event.currentTarget.value)}
                  class="input mt-1.5 w-full"
                /></label
              >{/if}
          {/if}
          <label
            >Language identifier<input
              value={String(value('language', ''))}
              oninput={(event) => set('language', event.currentTarget.value)}
              placeholder="en"
              class="input mt-1.5 w-full"
            />{@render bookOrigin('language')}</label
          >
          {#if exportMode !== 'subtitles'}<label
              >Title<input
                value={String(value('title', ''))}
                oninput={(event) => set('title', event.currentTarget.value)}
                class="input mt-1.5 w-full"
              />{@render bookOrigin('title')}</label
            >{/if}
          {#if ['media', 'audio'].includes(exportMode)}<label
              >Author / artist<input
                value={String(value('artist', ''))}
                oninput={(event) => set('artist', event.currentTarget.value)}
                class="input mt-1.5 w-full"
              />{@render bookOrigin('artist')}</label
            >
            <label
              >Album / series<input
                value={String(value('album', ''))}
                oninput={(event) => set('album', event.currentTarget.value)}
                class="input mt-1.5 w-full"
              /></label
            >
            <label
              >Genre<input
                value={String(value('genre', 'Audiobook'))}
                oninput={(event) => set('genre', event.currentTarget.value)}
                class="input mt-1.5 w-full"
              /></label
            >
            <div
              class="rounded-xl bg-[var(--accent-soft)] p-3 text-xs leading-relaxed sm:col-span-2"
            >
              <strong>Narration audio</strong>
              <p class="muted mt-1">
                M4B carries book metadata, cover artwork, and chapter markers
                from the generation plan.
              </p>
            </div>
          {/if}
        </div>
        {#if ['media', 'audio'].includes(exportMode)}<aside
            class="rounded-2xl border border-[var(--line)] p-4"
          >
            <div class="text-sm font-semibold">Cover artwork</div>
            {#if selectedCover}<button
                onclick={() => {
                  preview = selectedCover;
                }}
                class="mt-3 block aspect-square w-full overflow-hidden rounded-xl bg-[var(--paper)]"
                ><img
                  src={projectLinkUrl(
                    `/api/v1/artifacts/${selectedCover.id}/content`
                  )}
                  alt={artifactFilename(selectedCover)}
                  class="size-full object-cover"
                /></button
              >
              <div class="muted mt-2 truncate text-xs">
                {coverName(selectedCover)}
              </div>{:else}<div
                class="muted mt-3 grid aspect-square place-items-center rounded-xl border border-dashed border-[var(--line)] text-center text-xs"
              >
                No cover selected
              </div>{/if}<select
              value={coverId}
              onchange={(event) =>
                set('cover_artifact_id', event.currentTarget.value)}
              class="input w-full mt-3"
              ><option value="">No cover</option>{#each images as image}<option
                  value={image.id}>{coverName(image)}</option
                >{/each}</select
            >
            <div class="mt-3 flex gap-2">
              <label class="tool flex flex-1 cursor-pointer justify-center"
                ><ImagePlus size={15} /> Upload<input
                  type="file"
                  accept="image/png,image/jpeg,image/webp"
                  onchange={uploadCover}
                  class="sr-only"
                /></label
              ><button
                onclick={() => set('cover_artifact_id', '')}
                disabled={!coverId}
                class="tool"
                aria-label="Remove cover"><Trash2 size={15} /></button
              >
            </div>
          </aside>{/if}
      </div>
    {:else}
      <div class="mt-6 space-y-5">
        <div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
          <label
            >Export target<select
              value={exportMode}
              onchange={(event) =>
                set('export_mode', event.currentTarget.value)}
              class="input mt-1.5 w-full"
              ><option value="media"
                >{hasSourceVideo
                  ? 'Rendered video'
                  : 'Voiceover audio and companion files'}</option
              ><option value="audio">Audio only — soundtrack file</option
              ><option value="subtitles">Subtitles only</option><option
                value="text">Concatenated text only</option
              ></select
            ></label
          >
          {#if mediaOutput}
            {#if hasSourceAudio}<label
                >Audio result<select
                  value={audioMode}
                  onchange={(event) =>
                    set('audio_mode', event.currentTarget.value)}
                  class="input mt-1.5 w-full"
                  ><option value="mixed"
                    >Mixed source and voiceover (recommended)</option
                  ><option value="preserve">Preserve source audio</option
                  ><option value="dubbing_only">Voiceover only</option></select
                ></label
              >{:else}<div
                class="rounded-xl bg-[var(--accent-soft)] p-3 text-xs"
              >
                <strong>Voiceover only</strong>
                <p class="muted mt-1">
                  This source has no soundtrack to preserve or mix.
                </p>
              </div>{/if}
            {#if rendersVideo}<label
                >Subtitles<select
                  value={subtitleMode}
                  onchange={(event) =>
                    set('subtitle_mode', event.currentTarget.value)}
                  class="input mt-1.5 w-full"
                  ><option value="none">No subtitles</option><option
                    value="soft">Soft / selectable tracks</option
                  ><option value="burned">Burned into video</option></select
                ></label
              >{#if audioMode !== 'preserve'}<label
                  >AAC audio bitrate<input
                    value={String(value('burn_audio_bitrate', '192k'))}
                    oninput={(event) =>
                      set('burn_audio_bitrate', event.currentTarget.value)}
                    class="input mt-1.5 w-full"
                    placeholder="192k"
                    inputmode="text"
                  /><span class="muted mt-1 block text-xs font-normal"
                    >Used for the new voiceover or mixed MP4 soundtrack.</span
                  ></label
                >{/if}
            {:else}<label
                >Audio format<select
                  value={String(value('format', 'wav'))}
                  onchange={(event) => set('format', event.currentTarget.value)}
                  class="input mt-1.5 w-full"
                  ><option value="wav">PCM WAV</option><option value="mp3"
                    >MP3</option
                  ><option value="opus">Opus</option><option value="flac"
                    >FLAC</option
                  ></select
                ></label
              >{#if formatUsesBitrate(outputFormat)}<label
                  >Bitrate<input
                    value={String(value('bitrate', '192k'))}
                    oninput={(event) =>
                      set('bitrate', event.currentTarget.value)}
                    class="input mt-1.5 w-full"
                  /></label
                >{/if}{/if}
          {:else if exportMode === 'subtitles'}<label
              >Subtitle format<select
                value={String(value('subtitle_format', 'srt'))}
                onchange={(event) =>
                  set('subtitle_format', event.currentTarget.value)}
                class="input mt-1.5 w-full"
                ><option value="srt">SubRip (.srt)</option><option value="vtt"
                  >WebVTT (.vtt)</option
                ></select
              ></label
            >{/if}
          {#if ['subtitles', 'text'].includes(exportMode) || (rendersVideo && subtitleMode !== 'none')}<label
              >Subtitle tracks<select
                value={String(value('subtitle_selection', 'auto'))}
                onchange={(event) =>
                  set('subtitle_selection', event.currentTarget.value)}
                class="input mt-1.5 w-full"
                ><option value="auto">Automatic (available documents)</option
                ><option value="source" disabled={unavailableSource}
                  >Source / corrected</option
                ><option value="translation" disabled={unavailableTranslation}
                  >Translation</option
                ><option
                  value="dual"
                  disabled={unavailableSource || unavailableTranslation}
                  >Source and translation</option
                ></select
              >{#if subtitleChoiceIssue}<small
                  class="mt-2 block text-[var(--warning)]"
                  >{subtitleChoiceIssue}</small
                >{/if}
            </label>{/if}
        </div>

        {#if exportMode === 'audio'}
          <label
            class="flex items-start gap-3 rounded-xl border border-[var(--line)] p-4"
          >
            <input
              type="checkbox"
              checked={Boolean(value('audio_match_source_duration', true))}
              onchange={(event) =>
                set('audio_match_source_duration', event.currentTarget.checked)}
            />
            <span>
              <strong>Match the recording timeline</strong>
              <span class="muted mt-1 block text-xs"
                >Preserve the introduction, pauses and ending for an alternative
                audio track. Speech extending beyond the recording is reported,
                not silently clipped.</span
              >
            </span>
          </label>
        {/if}

        {#if mediaOutput && hasSourceAudio && audioMode === 'mixed'}
          <fieldset class="rounded-2xl border border-[var(--line)] p-5">
            <legend class="px-2 text-sm font-semibold">Soundtrack mix</legend>
            <p class="muted text-xs">
              Voiceover is normalized first, the source ducks only while speech
              is present, and a true-peak limiter prevents clipping.
            </p>
            <div class="mt-4 grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
              <label
                >Source level (dB)<input
                  type="number"
                  min="-60"
                  max="12"
                  step="0.5"
                  value={Number(value('mix_source_gain_db', 0))}
                  onchange={(event) => commitLevel(event, 'mix_source_gain_db')}
                  onblur={(event) => restoreLevel(event, 'mix_source_gain_db')}
                  class="input mt-1.5 w-full"
                /></label
              >
              <label
                >Voiceover level (dB)<input
                  type="number"
                  min="-30"
                  max="12"
                  step="0.5"
                  value={Number(value('mix_voice_gain_db', 0))}
                  onchange={(event) => commitLevel(event, 'mix_voice_gain_db')}
                  onblur={(event) => restoreLevel(event, 'mix_voice_gain_db')}
                  class="input mt-1.5 w-full"
                /></label
              >
              <label
                >Ducking<select
                  value={String(value('mix_ducking', 'strong'))}
                  onchange={(event) =>
                    set('mix_ducking', event.currentTarget.value)}
                  class="input mt-1.5 w-full"
                  ><option value="very_strong"
                    >Very strong (voice priority)</option
                  ><option value="strong">Strong (recommended)</option><option
                    value="balanced">Balanced</option
                  ><option value="gentle">Gentle</option><option value="off"
                    >Off</option
                  ></select
                ></label
              >
              <label
                >Voice loudness target (LUFS)<input
                  type="number"
                  min="-30"
                  max="-8"
                  step="0.5"
                  value={Number(value('mix_voice_lufs', -16))}
                  onchange={(event) => commitLevel(event, 'mix_voice_lufs')}
                  onblur={(event) => restoreLevel(event, 'mix_voice_lufs')}
                  class="input mt-1.5 w-full"
                /></label
              >
              <label
                >Ducking attack (ms)<input
                  type="number"
                  min="1"
                  max="2000"
                  value={Number(value('mix_attack_ms', 25))}
                  onchange={(event) => commitLevel(event, 'mix_attack_ms')}
                  onblur={(event) => restoreLevel(event, 'mix_attack_ms')}
                  class="input mt-1.5 w-full"
                /></label
              >
              <label
                >Ducking release (ms)<input
                  type="number"
                  min="10"
                  max="5000"
                  value={Number(value('mix_release_ms', 350))}
                  onchange={(event) => commitLevel(event, 'mix_release_ms')}
                  onblur={(event) => restoreLevel(event, 'mix_release_ms')}
                  class="input mt-1.5 w-full"
                /></label
              >
            </div>
            <div
              class="mt-4 flex flex-wrap items-end gap-3 rounded-xl bg-[var(--accent-soft)] p-3"
            >
              <label class="w-40 text-xs font-semibold"
                >Preview from (optional)<input
                  type="number"
                  min="0"
                  max="604800"
                  step="1"
                  bind:value={previewStartSeconds}
                  placeholder="Auto"
                  class="input mt-1.5 w-full"
                /></label
              >
              <div class="min-w-48 flex-1 text-xs">
                <strong>Check the balance before exporting</strong>
                <p class="muted mt-1">
                  Renders 12 seconds from the assembled audio version with the
                  current, unsaved mix controls. Leave the start blank to jump
                  to the first voiceover automatically.
                </p>
              </div>
              {#if previewBusy}<button
                  type="button"
                  onclick={cancelMixPreview}
                  class="tool"><Square size={14} /> Stop preview</button
                >{:else}<button
                  type="button"
                  onclick={previewMix}
                  disabled={!generationRunId || busy}
                  class="tool primary disabled:opacity-50"
                  ><Play size={15} /> Preview 12 seconds</button
                >{/if}
            </div>
            {#if previewBusy}<p
                class="muted mt-2 flex items-center gap-2 text-xs"
                role="status"
              >
                <LoaderCircle class="animate-spin" size={14} /> Rendering the preview
                with the production mix filters…
              </p>{:else if !generationRunId}<p class="muted mt-2 text-xs">
                Select a completed audio version above to preview its mix.
              </p>{/if}
          </fieldset>
        {/if}

        {#if mediaOutput}
          <fieldset class="rounded-2xl border border-[var(--line)] p-5">
            <legend class="px-2 text-sm font-semibold"
              >Voiceover synchronization</legend
            >
            <p class="muted text-xs">
              Timing is recalculated against each remaining subtitle window so
              long lines cannot silently compound drift.
            </p>
            <div class="mt-4 grid gap-4 sm:grid-cols-2">
              <label
                >Maximum start delay (ms)<input
                  type="number"
                  min="0"
                  max="10000"
                  step="50"
                  value={Number(audioValue('synchronization_delay_ms', 800))}
                  oninput={(event) =>
                    setAudio(
                      'synchronization_delay_ms',
                      Number(event.currentTarget.value)
                    )}
                  class="input mt-1.5 w-full"
                /></label
              >
              <label
                >Maximum speed-up<input
                  type="number"
                  min="1"
                  max="4"
                  step="0.01"
                  value={Number(audioValue('synchronization_speed', 1.15))}
                  oninput={(event) =>
                    setAudio(
                      'synchronization_speed',
                      Number(event.currentTarget.value)
                    )}
                  class="input mt-1.5 w-full"
                /></label
              >
              <label
                >Sentence gap within a block (ms)<input
                  type="number"
                  min="0"
                  max="5000"
                  step="10"
                  value={Number(
                    audioValue('synchronization_sentence_gap_ms', 100)
                  )}
                  oninput={(event) =>
                    setAudio(
                      'synchronization_sentence_gap_ms',
                      Number(event.currentTarget.value)
                    )}
                  class="input mt-1.5 w-full"
                /></label
              >
              <label
                >Minimum block gap (ms)<input
                  type="number"
                  min="0"
                  max="5000"
                  step="10"
                  value={Number(
                    audioValue('synchronization_min_block_gap_ms', 100)
                  )}
                  oninput={(event) =>
                    setAudio(
                      'synchronization_min_block_gap_ms',
                      Number(event.currentTarget.value)
                    )}
                  class="input mt-1.5 w-full"
                /></label
              >
            </div>
            <p class="muted mt-3 text-xs">
              The minimum block gap remains during catch-up. Longer pauses are
              preserved; set it to 0 to disable the minimum.
            </p>
          </fieldset>
        {/if}

        {#if exportMode === 'media' && hasSourceVideo}
          <details class="rounded-2xl border border-[var(--line)] p-5">
            <summary class="cursor-pointer text-sm font-semibold">
              Advanced video encoding
              <span class="muted ml-1 font-normal"
                >· {subtitleMode === 'burned' || videoTranscode
                  ? 'transcoding enabled'
                  : 'source video preserved'}</span
              >
            </summary>
            <p class="muted mt-2 text-xs">
              Change the output resolution, encoder, quality, or source-audio
              codec. Soft subtitles and videos without subtitles can retain the
              source video stream unless transcoding is enabled.
            </p>
            {#if subtitleMode === 'burned'}<div
                class="mt-4 rounded-xl bg-[var(--accent-soft)] p-3 text-xs"
              >
                Burned subtitles require video transcoding. Scaling runs before
                the text is rendered so it remains sharp.
              </div>{:else}<label
                class="mt-4 flex items-start gap-2 rounded-xl border border-[var(--line)] p-3 text-sm"
              >
                <input
                  type="checkbox"
                  checked={videoTranscode}
                  onchange={(event) =>
                    set('video_transcode', event.currentTarget.checked)}
                  class="mt-0.5"
                />
                <span
                  ><strong>Transcode the video stream</strong><span
                    class="muted mt-1 block text-xs"
                    >Enable this to apply the resolution and encoder settings
                    below.</span
                  ></span
                >
              </label>{/if}
            <fieldset
              class="mt-4 grid gap-3 sm:grid-cols-2 lg:grid-cols-3"
              disabled={subtitleMode !== 'burned' && !videoTranscode}
            >
              <label
                >Output resolution<select
                  value={String(value('burn_video_resolution', 'source'))}
                  onchange={(event) =>
                    set('burn_video_resolution', event.currentTarget.value)}
                  class="input mt-1.5 w-full"
                  ><option value="source">Source resolution</option><option
                    value="360p">360p</option
                  ><option value="480p">480p</option><option value="720p"
                    >720p (HD)</option
                  ><option value="1080p">1080p (Full HD)</option><option
                    value="1440p">1440p (QHD)</option
                  ><option value="2160p">2160p (4K)</option></select
                ></label
              ><label
                >Video encoder<select
                  value={String(value('burn_video_encoder', 'libx264'))}
                  onchange={(event) =>
                    set('burn_video_encoder', event.currentTarget.value)}
                  class="input mt-1.5 w-full"
                  >{#if !burnVideoEncoders.some((item) => item.id === String(value('burn_video_encoder', 'libx264')))}<option
                      value={String(value('burn_video_encoder', 'libx264'))}
                      >{String(value('burn_video_encoder', 'libx264'))} (currently
                      unavailable)</option
                    >{/if}{#each burnVideoEncoders as encoder}<option
                      value={encoder.id}>{encoder.label}</option
                    >{/each}</select
                ></label
              ><label
                >Quality<input
                  value={Number(value('burn_video_quality', 18))}
                  oninput={(event) =>
                    set(
                      'burn_video_quality',
                      Number(event.currentTarget.value)
                    )}
                  type="number"
                  min="0"
                  max="51"
                  step="1"
                  class="input mt-1.5 w-full"
                /></label
              ><label
                >Encoding speed<select
                  value={String(value('burn_video_speed', 'balanced'))}
                  onchange={(event) =>
                    set('burn_video_speed', event.currentTarget.value)}
                  class="input mt-1.5 w-full"
                  ><option value="fast">Fast</option><option value="balanced"
                    >Balanced</option
                  ><option value="quality">Quality</option></select
                ></label
              >{#if audioMode === 'preserve'}<label
                  >Source audio<select
                    value={String(value('burn_audio_codec', 'copy'))}
                    onchange={(event) =>
                      set('burn_audio_codec', event.currentTarget.value)}
                    class="input mt-1.5 w-full"
                    ><option value="copy">Copy without transcoding</option
                    ><option value="aac">Transcode to AAC</option></select
                  ></label
                >{/if}{#if audioMode === 'preserve' && value('burn_audio_codec', 'copy') === 'aac'}<label
                  >AAC bitrate<input
                    value={String(value('burn_audio_bitrate', '192k'))}
                    oninput={(event) =>
                      set('burn_audio_bitrate', event.currentTarget.value)}
                    class="input mt-1.5 w-full"
                  /></label
                >{/if}
            </fieldset>
            {#if audioMode !== 'preserve'}<p class="muted mt-4 text-xs">
                If speech runs past the video, you can stop the export or freeze
                the last frame for the full extra duration. Extending the video
                requires reencoding.
              </p>{/if}
          </details>
        {/if}
      </div>
    {/if}
  {/if}
</section>
{#if preview}<ArtifactPreview
    artifact={preview}
    onclose={() => (preview = null)}
  />{/if}

<style>
  .tool {
    display: flex;
    align-items: center;
    gap: 0.4rem;
    border: 1px solid var(--line);
    border-radius: 0.65rem;
    padding: 0.55rem 0.75rem;
    min-height: 2.75rem;
    font-size: 0.8125rem;
    font-weight: 700;
  }
  .tool.primary {
    background: var(--action-bg);
    color: white;
  }
  .tool.primary:hover {
    background: var(--action-hover);
  }
  .tool:disabled {
    opacity: 0.4;
  }
  label {
    font-size: 0.875rem;
    font-weight: 650;
  }
</style>
