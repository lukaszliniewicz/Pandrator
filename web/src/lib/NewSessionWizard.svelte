<script lang="ts">
  import { apiTimestamp } from './run-metrics';
  import { errorMessage } from './errors';
  import {
    ArrowLeft,
    ArrowRight,
    AudioLines,
    BookOpenText,
    Captions,
    CircleAlert,
    FileText,
    FolderOpen,
    Gauge,
    Link2,
    Scissors,
    Trash2,
    Upload,
    X
  } from '@lucide/svelte';
  import { untrack } from 'svelte';
  import {
    ApiError,
    createId,
    uploadFailure,
    uploadManagedFile,
    uploadsInParts
  } from './api';
  import { sessionApi, sourceApi } from './domain-api';
  import type { SessionRecord, SourceAsset } from './api-models';
  import { appState } from './app-state.svelte';
  import { translatesNothing } from './language-registry';
  import { LANGUAGE_OPTIONS } from './settings-fields';
  import SearchReplaceBar from './SearchReplaceBar.svelte';
  import { editMatch, showMatch } from './search-highlight';
  import { modalFocus } from './modal-focus';
  import LanguagePicker from './LanguagePicker.svelte';
  import TranscriptionStart from './TranscriptionStart.svelte';
  import { languageLabel } from './language-registry';
  import { ACCEPT_VIDEO, isAudioName, isVideoName } from './source-types';
  import {
    bringsCaptions,
    libraryFilename,
    pastedExtension,
    pastedFile,
    sourceMisfit
  } from './source-fit';
  let {
    initialKind = 'audiobook',
    startAtSource = false,
    initialFolder,
    onclose
  }: {
    initialKind?: 'audiobook' | 'subtitles' | 'voiceover' | 'media_edit';
    startAtSource?: boolean;
    initialFolder?: {
      id: string;
      revision: number;
      name: string;
      workspace_id?: string;
    };
    onclose: () => void;
  } = $props();
  // Keep the creation destination stable for the lifetime of this dialog.
  const workspaceId = untrack(() =>
    appState.collaborationEnabled ? appState.activeWorkspaceId : undefined
  );
  const folder = untrack(() =>
    initialFolder ? { ...initialFolder } : undefined
  );
  const destinationWorkspace = untrack(() =>
    appState.activeWorkspace ? { ...appState.activeWorkspace } : undefined
  );
  let step = $state(untrack(() => (startAtSource ? 2 : 1)));
  let kind = $state<'audiobook' | 'subtitles' | 'voiceover' | 'media_edit'>(
    untrack(() => initialKind)
  );
  let interfaceMode = $state<'simple' | 'advanced'>('simple');
  let custom = $state(false);
  let sourceMode = $state<'upload' | 'paste' | 'url' | 'reuse' | 'later'>(
    'upload'
  );
  // Lists, as the fields want them: a field that comes back shows its file.
  let sourceFiles = $state<FileList | null>(null);
  let captionFiles = $state<FileList | null>(null);
  const sourceFile = $derived(sourceFiles?.[0] ?? null);
  let pastedText = $state('');
  let sourceUrl = $state('');
  let sourceAssetId = $state('');
  // Chosen here only when the saved engine cannot transcribe.
  let sttEngine = $state('');
  let sttEngineName = $state('');
  let reusableSources = $state<SourceAsset[]>([]);
  let sourcesBusy = $state(false);
  let sourcesError = $state('');
  let sourcesRequested = false;
  let name = $state('');
  // An audiobook has no recording to tell the language from, so its field
  // starts filled in, from whichever entrance the wizard was opened.
  let languageFilledIn = untrack(
    () => startAtSource && initialKind === 'audiobook'
  );
  let sourceLanguage = $state(
    untrack(() => (languageFilledIn ? 'en' : 'auto'))
  );
  let generateVoiceover = $state(false);
  let correct = $state(false);
  let translationMode = $state<'none' | 'single' | 'multilingual'>('none');
  const translate = $derived(
    translationMode === 'single' && kind !== 'audiobook'
  );
  const multilingual = $derived(
    translationMode === 'multilingual' && kind !== 'audiobook' && !custom
  );
  let targetLanguages = $state<string[]>([]);
  let targetLanguage = $state('en');
  let multilingualVoiceover = $state(
    untrack(() => initialKind === 'voiceover')
  );
  const correctionEnabled = $derived(correct);
  const sourceGeneratesAudio = $derived(
    !multilingual &&
      (kind === 'voiceover' ||
        kind === 'audiobook' ||
        (kind === 'media_edit' && generateVoiceover))
  );
  const sameLanguage = $derived(
    translate && translatesNothing(sourceLanguage, targetLanguage)
  );
  const languageSelectionValid = $derived(
    Boolean(sourceLanguage) &&
      !(kind === 'audiobook' && sourceLanguage === 'auto') &&
      !sameLanguage &&
      (!multilingual ||
        (targetLanguages.length > 0 &&
          targetLanguages.length <= 20 &&
          !targetLanguages.includes(sourceLanguage.toLowerCase())))
  );
  let keepSourceSubtitles = $state(true);
  let carrySourceSubtitleSettings = $state(false);
  let subtitleMode = $state<'none' | 'soft' | 'burned'>('soft');
  let subtitleExport = $state<'srt' | 'vtt' | 'text'>('srt');
  let normalizeText = $state(true);
  let optimizeTts = $state(false);
  // The format of the workspace, and another one if somebody chooses it here.
  let usualFormat = $state('');
  let chosenFormat = $state('');
  const audiobookFormat = $derived(chosenFormat || usualFormat || 'm4b');
  void sessionApi
    .defaults('output', { workspaceId })
    .then((defaults) => {
      usualFormat = String(defaults.value?.format || 'm4b');
    })
    // Not known: the project keeps the format that is shown.
    .catch(() => {});
  let creating = $state(false);
  let leaving = false;
  let closeRefused = $state(false);
  // Set while the source is being sent; what the server does with it is not stopped.
  let sending = $state<AbortController>();
  // Closing would not stop the upload, and the page would change later on.
  function close() {
    if (creating) closeRefused = true;
    else onclose();
  }
  let progress = $state(0);
  let progressDetail = $state('');
  let error = $state('');
  let createdSessionId = $state('');
  let creationRequest: { signature: string; key: string } | null = null;
  let duplicateFromServer = $state<SessionRecord | null>(null);
  let pastedTextArea = $state<HTMLTextAreaElement>();

  const duplicateSession = $derived(
    appState.sessions.find(
      (item) =>
        item.name.trim().toLocaleLowerCase() === name.trim().toLocaleLowerCase()
    ) ??
      (duplicateFromServer?.name.trim().toLocaleLowerCase() ===
      name.trim().toLocaleLowerCase()
        ? duplicateFromServer
        : null)
  );

  function isReusableMedia(item: SourceAsset) {
    const mime = String(item.mime_type ?? '').toLowerCase();
    return mime.startsWith('video/') || isVideoName(item.kind ?? '');
  }
  const reusableCandidates = $derived(
    kind === 'media_edit'
      ? reusableSources.filter(isReusableMedia)
      : reusableSources
  );
  const reusedSource = $derived(
    reusableCandidates.find((item) => item.id === sourceAssetId)
  );
  // Of the way that is chosen now, whatever another one still holds.
  const sourceFilename = $derived(
    sourceMode === 'upload'
      ? (sourceFile?.name ?? '')
      : sourceMode === 'reuse'
        ? reusedSource
          ? libraryFilename(reusedSource)
          : ''
        : sourceMode === 'paste' && pastedText.trim()
          ? `pasted${pastedExtension(pastedText)}`
          : ''
  );
  const misfit = $derived(custom ? null : sourceMisfit(kind, sourceFilename));
  const takesCaptions = $derived(
    kind === 'media_edit'
      ? sourceMode !== 'later'
      : kind !== 'audiobook' &&
          ['upload', 'reuse'].includes(sourceMode) &&
          (isVideoName(sourceFilename) || isAudioName(sourceFilename))
  );
  const captionFile = $derived(
    takesCaptions ? (captionFiles?.[0] ?? null) : null
  );
  const captionsMisfit = $derived(
    kind !== 'media_edit' && captionFile && !bringsCaptions(captionFile.name)
  );
  const sourceReady = $derived(
    !captionsMisfit &&
      (sourceMode === 'later' ||
        (sourceMode === 'url'
          ? Boolean(sourceUrl.trim())
          : Boolean(sourceFilename) && !misfit))
  );
  const needsTranscription = $derived(
    kind !== 'audiobook' &&
      sourceMode !== 'later' &&
      !captionFile &&
      !bringsCaptions(sourceFilename)
  );
  const pipeline = $derived([
    ...(kind === 'audiobook'
      ? ['Clean source']
      : needsTranscription
        ? ['Transcribe']
        : ['Use subtitles']),
    ...(kind === 'media_edit' ? ['Plan and review cuts', 'Render edit'] : []),
    ...(kind !== 'audiobook' && correctionEnabled ? ['Correct'] : []),
    ...(kind !== 'audiobook' && translate ? ['Translate'] : []),
    ...(multilingual
      ? [
          'Review source',
          `Create ${targetLanguages.length} language versions`,
          'Translate each language'
        ]
      : []),
    ...(kind === 'audiobook' ? ['Segment narration'] : []),
    ...((!multilingual &&
      (kind === 'voiceover' || (kind === 'media_edit' && generateVoiceover))) ||
    (kind === 'audiobook' && normalizeText)
      ? ['Deterministic speech normalization']
      : []),
    ...(kind === 'audiobook' && optimizeTts ? ['LLM speech optimization'] : []),
    ...(sourceGeneratesAudio || (multilingual && multilingualVoiceover)
      ? [multilingual ? 'Voice & audio in each language' : 'Generate audio']
      : []),
    kind === 'subtitles'
      ? subtitleExport === 'text'
        ? 'Export text'
        : `Export ${subtitleExport.toUpperCase()}`
      : 'Export'
  ]);

  async function loadSources() {
    sourcesRequested = true;
    sourcesBusy = true;
    sourcesError = '';
    try {
      reusableSources = (await sourceApi.list(false, true, workspaceId)).items;
      sourceAssetId ||=
        (kind === 'media_edit'
          ? reusableSources.find(isReusableMedia)?.id
          : reusableSources[0]?.id) ?? '';
    } catch (caught) {
      reusableSources = [];
      sourceAssetId = '';
      sourcesError = errorMessage(caught);
    } finally {
      sourcesBusy = false;
    }
  }
  $effect(() => {
    if (sourceMode === 'reuse' && !sourcesRequested) void loadSources();
  });

  const KIND_LABELS = {
    audiobook: 'audiobook',
    subtitles: 'subtitles',
    voiceover: 'voiceover',
    media_edit: 'recording edit'
  };
  function chooseKind(value: typeof kind, full = false) {
    if (value === 'audiobook' && sourceLanguage === 'auto') {
      sourceLanguage = 'en';
      languageFilledIn = true;
    } else if (value !== 'audiobook' && languageFilledIn) {
      if (sourceLanguage === 'en') sourceLanguage = 'auto';
      languageFilledIn = false;
    }
    kind = value;
    if (value === 'audiobook' || full) translationMode = 'none';
    if (value === 'voiceover') multilingualVoiceover = true;
    if (
      (value === 'audiobook' && sourceMode === 'url') ||
      (value === 'media_edit' && sourceMode === 'paste')
    )
      sourceMode = 'upload';
    if (
      value === 'media_edit' &&
      !reusableSources.some(
        (item) => item.id === sourceAssetId && isReusableMedia(item)
      )
    )
      sourceAssetId = reusableSources.find(isReusableMedia)?.id ?? '';
    custom = full;
    if (full) interfaceMode = 'advanced';
    step = 2;
  }
  let suggestedName = '';
  function inferName() {
    if (name.trim() && name !== suggestedName) return;
    const chosen =
      sourceMode === 'upload'
        ? sourceFile?.name
        : sourceMode === 'reuse'
          ? reusedSource?.display_name
          : '';
    suggestedName = chosen
      ? chosen
          .replace(/\.[^.]+$/, '')
          .replace(/[_-]+/g, ' ')
          .trim()
      : `New ${KIND_LABELS[kind]}`;
    name = suggestedName;
  }
  function nextFromSource() {
    if (!sourceReady) return;
    inferName();
    step = custom ? 4 : 3;
  }

  async function create(overwrite = false) {
    if (!name.trim() || !languageSelectionValid || createdSessionId) return;
    const existing = duplicateSession;
    if (existing && !overwrite) {
      error = 'Choose whether to open the existing project or replace it.';
      return;
    }
    creating = true;
    closeRefused = false;
    error = '';
    progress = 0.05;
    progressDetail = 'Creating project';
    try {
      const unique = name.trim();
      const included = custom
        ? []
        : [
            ...(kind === 'audiobook' ? ['clean_source', 'prepare_text'] : []),
            ...(needsTranscription ? ['transcribe'] : []),
            ...(kind === 'media_edit' ? ['edit_media'] : []),
            ...(correctionEnabled ? ['correct'] : []),
            ...(translate ? ['translate'] : []),
            ...(sourceGeneratesAudio ? ['generate_audio'] : []),
            'export'
          ];
      const createBody: Parameters<typeof sessionApi.create>[0] = {
        name: unique,
        ...(workspaceId ? { workspace_id: workspaceId } : {}),
        ...(folder
          ? { folder_id: folder.id, folder_revision: folder.revision }
          : {}),
        interface_mode: interfaceMode,
        workflow_kind: kind,
        source_language: sourceLanguage,
        target_language: translate ? targetLanguage : null,
        workflow_preset: 'custom',
        included_stages: included,
        ...(multilingual
          ? {
              multilingual_setup: {
                target_languages: targetLanguages,
                generate_voiceover: multilingualVoiceover,
                keep_source_subtitles: keepSourceSubtitles,
                carry_source_subtitle_settings: carrySourceSubtitleSettings
              }
            }
          : {}),
        ...(overwrite && existing
          ? {
              overwrite_session_id: existing.id,
              overwrite_revision: existing.revision
            }
          : {})
      };
      const signature = JSON.stringify(createBody);
      if (creationRequest?.signature !== signature)
        creationRequest = { signature, key: createId() };
      const session = await sessionApi.create(createBody, creationRequest.key);
      createdSessionId = session.id;
      let sessionRevision = session.revision;
      progress = 0.15;
      progressDetail = 'Saving workflow plan';
      const current = await sessionApi.outcome(session.id);
      const value = {
        ...current.value,
        workflow_kind: kind,
        focus: custom ? 'custom' : 'guided',
        deliverables: {
          audiobook: kind === 'audiobook',
          subtitles: kind === 'subtitles' || subtitleMode !== 'none',
          voiceover:
            !multilingual &&
            (kind === 'voiceover' ||
              (kind === 'media_edit' && generateVoiceover)),
          edited_media: kind === 'media_edit'
        },
        transformations: {
          transcribe: needsTranscription,
          media_edit: kind === 'media_edit',
          correct: kind === 'audiobook' ? false : correctionEnabled,
          translate: kind === 'audiobook' ? false : translate,
          deterministic_normalization:
            kind === 'audiobook' ? normalizeText : true,
          llm_tts_document_optimization: false,
          llm_tts_optimization: kind === 'audiobook' && optimizeTts,
          generate_audio: sourceGeneratesAudio,
          rvc: false
        },
        inputs: {
          translation: correctionEnabled ? 'correction' : 'source',
          generation: translate
            ? 'translation'
            : correctionEnabled
              ? 'correction'
              : kind === 'media_edit'
                ? 'media_edit'
                : 'source'
        },
        export: {
          mode:
            kind === 'subtitles'
              ? subtitleExport === 'text'
                ? 'text'
                : 'subtitles'
              : 'media',
          audio: sourceGeneratesAudio ? 'generated' : 'preserve',
          subtitle_mode:
            kind === 'audiobook' || kind === 'subtitles'
              ? 'none'
              : subtitleMode,
          subtitle_format: subtitleExport === 'text' ? 'srt' : subtitleExport,
          subtitles: translate
            ? keepSourceSubtitles
              ? 'dual'
              : 'translation'
            : 'source',
          ...(translate ? { target_language: targetLanguage } : {})
        }
      };
      await sessionApi.updateOutcome(session.id, current.revision, value);
      progress = 0.3;
      progressDetail = 'Saving project settings';
      let completedSettings = 0;
      const updateSettings = async (
        section: string,
        next: Record<string, unknown>
      ) => {
        const stored = await sessionApi.settings(session.id, section);
        await sessionApi.saveSettings(session.id, section, stored.revision, {
          ...stored.override,
          ...next
        });
        completedSettings += 1;
        progress = 0.3 + 0.35 * (completedSettings / 4);
        progressDetail = `Saved project setting ${completedSettings} of 4`;
      };
      // Not known yet: the transcription finds the language that is spoken.
      const speechLanguage = translate
        ? targetLanguage
        : sourceLanguage === 'auto'
          ? null
          : sourceLanguage;
      const language = speechLanguage ? { language: speechLanguage } : {};
      const subtitleSelection = translate
        ? keepSourceSubtitles
          ? 'dual'
          : 'translation'
        : 'source';
      const outputSettings =
        kind === 'audiobook'
          ? {
              ...(audiobookFormat === usualFormat
                ? {}
                : { format: audiobookFormat }),
              ...language
            }
          : kind === 'subtitles'
            ? {
                export_mode: subtitleExport === 'text' ? 'text' : 'subtitles',
                subtitle_format:
                  subtitleExport === 'text' ? 'srt' : subtitleExport,
                subtitle_selection: subtitleSelection,
                subtitle_mode: 'none',
                audio_mode: 'preserve',
                ...language
              }
            : kind === 'media_edit'
              ? {
                  export_mode: 'media',
                  // Media-edit sessions resolve to "preserve", which would drop
                  // a generated voiceover, so keep the original under it instead.
                  audio_mode: sourceGeneratesAudio ? 'mixed' : 'preserve',
                  subtitle_mode: subtitleMode,
                  subtitle_selection: subtitleSelection,
                  ...language
                }
              : {
                  export_mode: 'media',
                  // A voiceover leaves audio_mode to the server, which mixes the
                  // voice over source audio and uses the voice alone otherwise.
                  ...(sourceGeneratesAudio ? {} : { audio_mode: 'preserve' }),
                  subtitle_mode: subtitleMode,
                  subtitle_selection: subtitleSelection,
                  ...language
                };
      await Promise.all([
        updateSettings('stt', {
          stt_language: sourceLanguage,
          ...(sttEngine && needsTranscription ? { stt_engine: sttEngine } : {})
        }),
        updateSettings('translation', {
          source_language: sourceLanguage,
          // Not chosen, not stored: Translate asks for it later.
          ...(translate ? { target_language: targetLanguage } : {})
        }),
        updateSettings('tts', language),
        updateSettings('output', outputSettings)
      ]);
      if ((sourceMode === 'reuse' && sourceAssetId) || captionFile) {
        sessionRevision = (await sessionApi.get(session.id)).revision;
      }
      let file =
        sourceMode === 'paste' && pastedText.trim()
          ? pastedFile(pastedText, unique)
          : sourceMode === 'upload'
            ? sourceFile
            : null;
      if (file) {
        progressDetail = 'Uploading source';
        const stop = new AbortController();
        const inParts = uploadsInParts(file);
        if (inParts) sending = stop;
        await uploadManagedFile(
          file,
          session.id,
          (value) => {
            progress = 0.65 + Math.max(0, Math.min(1, value)) * 0.3;
            // It starts to send again when the server has lost a part.
            sending = inParts && value < 1 ? stop : undefined;
            progressDetail =
              value < 1 ? 'Uploading source' : 'Finishing the source';
          },
          workspaceId,
          { signal: stop.signal }
        );
      } else if (sourceMode === 'url' && sourceUrl.trim()) {
        progress = 0.8;
        progressDetail = 'Queueing source download';
        await sessionApi.downloadSourceUrl(session.id, sourceUrl.trim());
      } else if (sourceMode === 'reuse' && sourceAssetId) {
        progress = 0.8;
        progressDetail = 'Attaching reusable source';
        const attachment = await sessionApi.attachSource(
          session.id,
          sourceAssetId,
          sessionRevision
        );
        sessionRevision = attachment.session_revision;
      }
      if (captionFile) {
        progress = 0.955;
        progressDetail = 'Uploading captions';
        const uploaded = await uploadManagedFile(
          captionFile,
          undefined,
          undefined,
          workspaceId
        );
        const captionSourceId = String(uploaded.source_asset_id ?? '');
        if (!captionSourceId)
          throw new Error(
            'The caption upload did not create a reusable source.'
          );
        const attachment = await sessionApi.attachSource(
          session.id,
          captionSourceId,
          sessionRevision,
          // Of an edit they guide the cuts, elsewhere they are the text.
          kind === 'media_edit' ? 'transcript' : 'primary'
        );
        sessionRevision = attachment.session_revision;
      }
      progress = 0.97;
      progressDetail = 'Opening project';
      progress = 1;
      leaving = true;
      location.href = `/sessions/${session.id}`;
    } catch (caught) {
      if (caught instanceof ApiError && caught.code === 'duplicate_session') {
        duplicateFromServer =
          (caught.details as { existing_session?: SessionRecord } | null)
            ?.existing_session ?? null;
        error = '';
      } else {
        error = sending?.signal.aborted
          ? 'The upload was stopped, and the project has no source yet.'
          : [
              errorMessage(caught),
              sending && sourceFile ? uploadFailure(caught, sourceFile) : ''
            ]
              .filter(Boolean)
              .join(' ');
        if (
          overwrite &&
          !createdSessionId &&
          caught instanceof ApiError &&
          caught.code === 'revision_conflict'
        ) {
          error =
            'This project changed before it could be replaced. Review the updated project before trying again.';
          await appState.refreshSessions().catch(() => undefined);
        }
      }
    } finally {
      creating = false;
      sending = undefined;
    }
  }
</script>

<svelte:window
  onbeforeunload={(event) => {
    if (creating && !leaving) event.preventDefault();
  }}
/>

<div
  class="fixed inset-0 z-50 grid items-start justify-items-center bg-black/40 p-4 pt-[max(1rem,5vh)] backdrop-blur-sm"
  role="presentation"
>
  <!-- svelte-ignore a11y_no_noninteractive_element_to_interactive_role -->
  <section
    use:modalFocus={{ onclose: close }}
    class="surface max-h-[90vh] w-full max-w-4xl overflow-y-auto rounded-[2rem] p-6 sm:p-9"
    role="dialog"
    aria-modal="true"
    aria-labelledby="wizard-title"
  >
    <header class="flex items-start justify-between gap-4">
      <div>
        <h1 id="wizard-title" class="text-2xl font-semibold">
          {step === 1
            ? 'What would you like to make?'
            : step === 2
              ? 'Choose the source'
              : step === 3
                ? 'Choose the result'
                : 'Review your project'}
        </h1>
        <p class="muted mt-1 text-sm">
          New project: {KIND_LABELS[kind]} · step {step} of 4
        </p>
        {#if destinationWorkspace}<p class="muted mt-2 text-sm">
            Create in {destinationWorkspace.kind === 'personal'
              ? 'My workspace (private)'
              : `${destinationWorkspace.name} (shared)`}
          </p>{/if}
        {#if folder}<p class="muted mt-1 text-sm">Folder: {folder.name}</p>{/if}
      </div>
      <button onclick={close} class="rounded-xl p-2" aria-label="Close"
        ><X size={20} /></button
      >
    </header>
    <fieldset
      disabled={creating}
      class="mt-5 rounded-xl border border-[var(--line)] p-3"
    >
      <legend class="px-1 text-sm font-semibold">Project interface</legend>
      <div class="grid gap-2 sm:grid-cols-2">
        {#each [{ value: 'simple', label: 'Simple', description: 'Source, progress, preview and output.' }, { value: 'advanced', label: 'Advanced', description: 'Edit wording, voices, delivery and detailed settings.' }] as mode}
          <label
            class="flex cursor-pointer items-start gap-3 rounded-lg border p-3"
            class:active={interfaceMode === mode.value}
          >
            <input
              type="radio"
              name="interface-mode"
              value={mode.value}
              bind:group={interfaceMode}
              class="mt-1 accent-[var(--accent)]"
            />
            <span
              ><strong>{mode.label}</strong><small class="muted mt-1 block"
                >{mode.description}</small
              ></span
            >
          </label>
        {/each}
      </div>
      <p class="muted mt-2 text-xs">
        You can switch later. This choice does not start any work.
      </p>
    </fieldset>
    {#if error}<div
        role="alert"
        class="mt-5 rounded-xl border border-[var(--danger)]/40 bg-[var(--danger-soft)] p-3 text-sm"
      >
        {error}
      </div>{/if}
    {#if step === 1}
      <div class="mt-7 grid gap-4 md:grid-cols-2 xl:grid-cols-4">
        <button onclick={() => chooseKind('audiobook')} class="choice"
          ><BookOpenText size={25} /><strong>Generate an audiobook</strong><span
            >Prepare a document or pasted text for narration.</span
          ></button
        ><button onclick={() => chooseKind('subtitles')} class="choice"
          ><Captions size={25} /><strong>Create subtitles</strong><span
            >Transcribe, refine, translate, and export.</span
          ></button
        ><button onclick={() => chooseKind('voiceover')} class="choice"
          ><AudioLines size={25} /><strong>Create a voiceover</strong><span
            >Start with media or an existing subtitle file.</span
          ></button
        ><button onclick={() => chooseKind('media_edit')} class="choice"
          ><Scissors size={25} /><strong>Edit a recording</strong><span
            >Remove setup, breaks, mistakes, or extract clips from a transcript.</span
          ></button
        >
      </div>
      <button
        onclick={() => chooseKind(kind, true)}
        class="mt-5 flex w-full items-center justify-center gap-2 rounded-xl border border-[var(--line)] px-4 py-3 text-sm font-semibold"
        ><Gauge size={17} /> Skip guidance and open a fully customizable project</button
      >
    {:else if step === 2}
      <div class="mt-7 grid gap-3 sm:grid-cols-5">
        {#each [{ id: 'upload', label: 'Upload', icon: Upload }, ...(kind === 'media_edit' ? [] : [{ id: 'paste', label: 'Paste', icon: FileText }]), ...(kind === 'audiobook' ? [] : [{ id: 'url', label: 'URL', icon: Link2 }]), { id: 'reuse', label: 'Reuse', icon: BookOpenText }, { id: 'later', label: 'Add later', icon: Gauge }] as mode}{@const Icon =
            mode.icon}<button
            onclick={() => (sourceMode = mode.id as typeof sourceMode)}
            class:active={sourceMode === mode.id}
            class="source-choice"><Icon size={18} />{mode.label}</button
          >{/each}
      </div>
      <div class="mt-5 rounded-2xl border border-[var(--line)] p-5">
        {#if sourceMode === 'upload'}
          <label class="text-sm font-semibold"
            >Source file<input
              type="file"
              accept={kind === 'media_edit' ? ACCEPT_VIDEO : undefined}
              bind:files={sourceFiles}
              class="input mt-2 block w-full"
            /></label
          >
        {:else if sourceMode === 'paste'}
          <textarea
            bind:this={pastedTextArea}
            bind:value={pastedText}
            rows="8"
            placeholder="Paste text here…"
            class="input w-full"></textarea>
          <div class="mt-2">
            <SearchReplaceBar
              texts={[pastedText]}
              onreplace={(updates) => {
                if (updates[0]) pastedText = updates[0].text;
              }}
              onnavigate={(match) => showMatch(pastedTextArea, match)}
              onedit={(match) => editMatch(pastedTextArea, match)}
              label="pasted source"
            />
          </div>
        {:else if sourceMode === 'url'}
          <label class="text-sm font-semibold"
            >Public media URL<input
              bind:value={sourceUrl}
              type="url"
              placeholder="https://www.youtube.com/watch?v=…"
              class="input mt-2 w-full"
            /></label
          >
          <p class="muted mt-3 text-xs leading-relaxed">
            Pandrator uses yt-dlp for supported public video and audio sites.
            Playlists are not downloaded automatically.
          </p>
        {:else if sourceMode === 'reuse'}
          <label class="text-sm font-semibold"
            >Source library<select
              bind:value={sourceAssetId}
              disabled={sourcesBusy}
              class="input mt-2 w-full"
              >{#each reusableCandidates as source}<option value={source.id}
                  >{source.display_name} · {source.kind}</option
                >{/each}</select
            ></label
          >
          {#if sourcesBusy}<p role="status" class="muted mt-3 text-sm">
              Loading sources…
            </p>{/if}
          {#if sourcesError}<p
              role="alert"
              class="mt-3 text-sm text-[var(--danger)]"
            >
              {sourcesError}
              <button class="underline" onclick={() => loadSources()}
                >Retry</button
              >
            </p>{/if}
          {#if kind === 'media_edit' && !reusableCandidates.length}<p
              class="muted mt-3 text-xs"
            >
              No reusable video sources are available yet.
            </p>{/if}
        {:else}
          <p class="muted text-sm">
            Create the project now and attach one or more sources from its
            Sources tab later.
          </p>
        {/if}
        {#if misfit}<div role="alert" class="mt-4 text-sm">
            <p>{misfit.message}</p>
            {#if misfit.instead}{@const instead = misfit.instead}<button
                onclick={() => chooseKind(instead)}
                class="mt-3 rounded-xl border border-[var(--line)] px-4 py-2.5 font-semibold"
                >{instead === 'audiobook'
                  ? 'Make an audiobook instead'
                  : 'Make a voiceover instead'}</button
              >{/if}
          </div>{/if}
        {#if kind === 'media_edit' && sourceMode !== 'later'}<div
            class="mt-5 border-t border-[var(--line)] pt-5"
          >
            <label class="text-sm font-semibold"
              >Zoom or other captions <span class="muted font-normal"
                >(optional)</span
              ><input
                type="file"
                accept=".srt,.vtt,.txt,text/plain,text/vtt,application/x-subrip"
                bind:files={captionFiles}
                class="input mt-2 block w-full"
              /></label
            >
            <p class="muted mt-2 text-xs leading-relaxed">
              Pandrator keeps speaker identity separately from subtitle text. If
              you omit captions, the selected ASR backend supplies both the
              words and timing. With captions, ASR is used as timing evidence.
            </p>
          </div>{:else if takesCaptions}<div
            class="mt-5 border-t border-[var(--line)] pt-5"
          >
            <label class="text-sm font-semibold"
              >Its subtitles <span class="muted font-normal">(optional)</span
              ><input
                type="file"
                accept=".srt,.vtt,text/vtt,application/x-subrip"
                bind:files={captionFiles}
                class="input mt-2 block w-full"
              /></label
            >
            {#if captionsMisfit}<p role="alert" class="mt-3 text-sm">
                Choose subtitles in the SRT or WebVTT format.
              </p>{/if}
          </div>{/if}
        {#if needsTranscription && sourceMode !== 'paste' && !misfit}
          <TranscriptionStart
            settings={{
              stt_language: sourceLanguage,
              ...(sttEngine ? { stt_engine: sttEngine } : {})
            }}
            newTab
            note={kind !== 'media_edit' && !sourceFile
              ? 'A subtitle file (SRT or WebVTT) needs none.'
              : ''}
            onuse={(id, name) => {
              sttEngine = id;
              sttEngineName = name;
            }}
          />
          {#if sttEngine}<p class="muted mt-4 text-sm">
              {sttEngineName} will transcribe this project.
            </p>{/if}
        {/if}
      </div>
    {:else if step === 3}
      {#if kind === 'audiobook'}
        <div class="mt-7 grid gap-4 md:grid-cols-2">
          {#if interfaceMode === 'advanced'}<label class="option"
              ><input type="checkbox" bind:checked={normalizeText} /><span
                ><strong>Normalize text for speech</strong><small
                  >Deterministically expands and cleans text patterns that
                  speech engines commonly misread. No provider cost.</small
                ></span
              ></label
            >
            <label class="option"
              ><input type="checkbox" bind:checked={optimizeTts} /><span
                ><strong>Optimize each segment with an LLM</strong><small
                  >Optional pronunciation and numeral cleanup immediately before
                  synthesis. Local models can run without API charges; remote
                  providers may incur cost.</small
                ></span
              ></label
            >
          {/if}<label class="text-sm font-semibold"
            >Narration language<select
              bind:value={sourceLanguage}
              class="input mt-2 w-full"
              >{#each LANGUAGE_OPTIONS.filter((item) => item.value !== 'auto') as item}<option
                  value={item.value}>{item.label}</option
                >{/each}</select
            ></label
          >
          <label class="text-sm font-semibold"
            >Audiobook format<select
              bind:value={
                () => audiobookFormat, (next) => (chosenFormat = next)
              }
              class="input mt-2 w-full"
              ><option value="m4b">M4B · chapters, metadata, and cover</option
              ><option value="mp3">MP3</option><option value="opus">Opus</option
              ><option value="flac">FLAC</option><option value="wav"
                >PCM WAV</option
              ></select
            ></label
          >
          {#if interfaceMode === 'advanced'}<div
              class="rounded-2xl bg-[var(--accent-soft)] p-4 text-sm"
            >
              <strong>Document cleaning stays reviewable</strong>
              <p class="muted mt-1 text-xs leading-relaxed">
                Pandrator extracts and cleans the source first. Headings become
                editable chapter starts in Generation; the original file is
                preserved.
              </p>
            </div>{/if}
        </div>
      {:else}
        <div class="mt-7 grid gap-4 md:grid-cols-2">
          {#if kind === 'media_edit'}<div
              class="rounded-2xl bg-[var(--accent-soft)] p-4 text-sm md:col-span-2"
            >
              <strong>The edit remains reversible until you render it</strong>
              <p class="muted mt-1 text-xs leading-relaxed">
                An agent can suggest removals from your instructions. You will
                review the exact boundaries against video, waveform, and
                transcript before Pandrator creates a new media file.
              </p>
            </div>{/if}
          <label class="text-sm font-semibold"
            >Source language<select
              bind:value={sourceLanguage}
              class="input mt-2 w-full"
              >{#each LANGUAGE_OPTIONS as item}<option value={item.value}
                  >{item.label}</option
                >{/each}</select
            ></label
          >{#if interfaceMode === 'advanced'}<label class="option"
              ><input
                type="checkbox"
                checked={correctionEnabled}
                onchange={(event) => (correct = event.currentTarget.checked)}
              /><span
                ><strong>Correct same-language subtitles</strong><small
                  >Creates a reviewed source shared by all target languages. You
                  can skip this when the source subtitles are already suitable.</small
                ></span
              ></label
            >{/if}<label class="text-sm font-semibold">
            Translation workflow<select
              bind:value={translationMode}
              class="input mt-2 w-full"
            >
              <option value="none">Source language only</option>
              <option value="single">Translate into one language</option>
              <option value="multilingual"
                >Translate into multiple languages</option
              >
            </select>
          </label>
          {#if multilingual}<div
              class="space-y-4 rounded-2xl border border-[var(--line)] p-4 md:col-span-2"
            >
              <LanguagePicker
                bind:value={targetLanguages}
                excluded={[sourceLanguage]}
              />
              <label class="option"
                ><input
                  type="checkbox"
                  bind:checked={multilingualVoiceover}
                /><span
                  ><strong>Include voiceovers in each language</strong><small
                    >Choose a voice and review the speech plan inside each
                    language version before generation.</small
                  ></span
                ></label
              >
              <label class="option"
                ><input
                  type="checkbox"
                  bind:checked={keepSourceSubtitles}
                /><span
                  ><strong>Keep source subtitles alongside translations</strong
                  ><small
                    >Prepare both subtitle tracks for each language’s exports.</small
                  ></span
                ></label
              >
              <label class="option">
                <input
                  type="checkbox"
                  bind:checked={carrySourceSubtitleSettings}
                />
                <span
                  ><strong>Use source subtitle settings in new languages</strong
                  ><small
                    >By default, each new language uses automatic line-length
                    and reading-speed limits for its own language. Enable this
                    to carry the source’s custom limits.</small
                  ></span
                >
              </label>
              <p class="muted text-sm leading-6">
                Your language choices are saved now. Prepare the shared source,
                then add languages at Translate in the overview. Each language
                keeps its voices, settings and outputs. Translation and speech
                generation start separately.
              </p>
            </div>{/if}
          {#if translate}<label class="text-sm font-semibold"
              >Target language<select
                bind:value={targetLanguage}
                class="input mt-2 w-full"
                >{#each LANGUAGE_OPTIONS.filter((item) => item.value !== 'auto') as item}<option
                    value={item.value}>{item.label}</option
                  >{/each}</select
              >{#if sameLanguage}<span
                  class="mt-2 block text-xs font-normal text-[var(--danger)]"
                  role="alert"
                  >The source is already in this language. Choose another one.</span
                >{/if}</label
            ><label class="option"
              ><input type="checkbox" bind:checked={keepSourceSubtitles} /><span
                ><strong>Keep same-language subtitles</strong><small
                  >Allows source/translation dual-track exports.</small
                ></span
              ></label
            >{/if}{#if kind === 'media_edit' && !multilingual}<label
              class="option"
              ><input type="checkbox" bind:checked={generateVoiceover} /><span
                ><strong>Generate a voiceover after editing</strong><small
                  >Uses the retimed edited subtitles, so correction and
                  translation can still happen before speech generation.</small
                ></span
              ></label
            >{/if}{#if kind === 'subtitles'}<label class="text-sm font-semibold"
              >Export as<select
                bind:value={subtitleExport}
                class="input mt-2 w-full"
                ><option value="srt">SubRip (.srt)</option><option value="vtt"
                  >WebVTT (.vtt)</option
                ><option value="text">Concatenated plain text (.txt)</option
                ></select
              ><small class="muted mt-2 block font-normal"
                >This project exports subtitle documents, not rendered video.
                You can convert it to a voiceover project later.</small
              ></label
            >{:else}<label class="text-sm font-semibold"
              >Video subtitles<select
                bind:value={subtitleMode}
                class="input mt-2 w-full"
                ><option value="none">No subtitle track</option><option
                  value="soft">Soft / selectable subtitles</option
                ><option value="burned">Burn into video</option></select
              ></label
            >{/if}
        </div>
      {/if}
    {:else}
      <div class="mt-7 space-y-5">
        <div>
          <label class="text-sm font-semibold"
            >Project name<input
              bind:value={name}
              class="input mt-2 w-full"
            /></label
          >
          <p class="muted mt-3 text-sm">
            Choose a name that makes this project easy to find.
          </p>
        </div>
        <div
          class="rounded-2xl border border-[var(--line)] bg-[var(--paper)] p-5"
        >
          <div class="section-label">Prepared pipeline</div>
          <div class="mt-4 flex flex-wrap items-center gap-2">
            {#each pipeline as stage, index}<span
                class="rounded-lg bg-[var(--accent-soft)] px-3 py-2 text-sm font-semibold"
                >{stage}</span
              >{#if index < pipeline.length - 1}<ArrowRight
                  class="muted"
                  size={15}
                />{/if}{/each}
          </div>
          {#if multilingual}<p class="mt-4 text-sm">
              <strong
                >{targetLanguages.map(languageLabel).join(', ') ||
                  'Choose target languages'}</strong
              >
              · {multilingualVoiceover
                ? 'Subtitles and voiceovers'
                : 'Subtitles only'}
            </p>
            <p class="muted mt-2 text-sm">
              The source version prepares the source. Languages will guide you
              through review and creating the selected versions.
            </p>{/if}
          <p class="muted mt-4 text-xs">
            You can customize this plan later without deleting completed
            artifacts.
          </p>
        </div>
      </div>
      {#if duplicateSession && !creating}
        <div
          role="alert"
          class="mt-5 rounded-2xl border border-[var(--warning)]/40 bg-[var(--warning-soft)] p-4"
        >
          <div class="flex items-start gap-3">
            <CircleAlert
              class="mt-0.5 shrink-0 text-[var(--warning)]"
              size={19}
            />
            <div>
              <strong class="text-sm"
                >A project named “{duplicateSession.name}” already exists.</strong
              >
              <p class="muted mt-1 text-xs">
                It was last updated {new Date(
                  apiTimestamp(duplicateSession.updated_at)
                ).toLocaleString()}. Replacing it moves the older project to
                recoverable Trash before creating this project.
              </p>
            </div>
          </div>
          <div class="mt-4 flex flex-wrap gap-2">
            <a
              href={`/sessions/${duplicateSession.id}`}
              class="flex items-center gap-2 rounded-xl border border-[var(--line)] bg-[var(--paper-strong)] px-4 py-2.5 text-sm font-semibold"
              ><FolderOpen size={15} /> Open existing</a
            ><button
              onclick={() => create(true)}
              disabled={creating ||
                Boolean(createdSessionId) ||
                !languageSelectionValid}
              class="flex items-center gap-2 rounded-xl border border-[var(--danger)]/40 px-4 py-2.5 text-sm font-semibold text-[var(--danger)]"
              ><Trash2 size={15} />
              {creating ? 'Replacing...' : 'Replace older project'}</button
            >
          </div>
        </div>
      {/if}
      {#if createdSessionId && error}<p class="mt-4 text-sm">
          Your project and saved plan are available. Continue there to finish
          source setup.
        </p>
        <a
          href={`/sessions/${createdSessionId}`}
          class="mt-3 inline-block text-sm font-semibold text-[var(--accent)]"
          >Open saved project</a
        >{/if}
      {#if creating}<div class="mt-5">
          <div class="mb-1.5 flex items-center justify-between gap-3 text-xs">
            <span class="muted truncate">{progressDetail}</span><span
              class="muted shrink-0 tabular-nums"
              >{Math.round(progress * 100)}%</span
            >
          </div>
          <div
            class="h-2 overflow-hidden rounded-full bg-[var(--line)]"
            role="progressbar"
            aria-label="Project creation progress"
            aria-valuemin="0"
            aria-valuemax="100"
            aria-valuenow={Math.round(progress * 100)}
          >
            <div
              class="h-full bg-[var(--accent)] transition-[width]"
              style={`width:${progress * 100}%`}
            ></div>
          </div>
          {#if closeRefused}<p role="status" class="mt-3 text-sm">
              Your project is still being made. This window closes by itself
              when it is done.
            </p>{/if}
          {#if sending}<button
              onclick={() => sending?.abort()}
              class="btn btn-secondary mt-3">Stop upload</button
            >{/if}
        </div>{/if}
    {/if}
    {#if step > 1}<footer class="mt-8 flex items-center justify-between">
        <button
          onclick={() => (step -= 1)}
          disabled={creating}
          class="flex items-center gap-2 rounded-xl border border-[var(--line)] px-4 py-2.5 text-sm font-semibold"
          ><ArrowLeft size={16} />
          {step === 2 && startAtSource ? 'Change task' : 'Back'}</button
        >{#if step === 2}<button
            onclick={nextFromSource}
            disabled={!sourceReady}
            class="primary disabled:opacity-40"
            >Continue <ArrowRight size={16} /></button
          >{:else if step === 3}<button
            onclick={() => {
              inferName();
              step = 4;
            }}
            disabled={!languageSelectionValid}
            class="primary disabled:opacity-40"
            >Review <ArrowRight size={16} /></button
          >{:else}<button
            onclick={() => create()}
            disabled={creating ||
              Boolean(createdSessionId) ||
              !name.trim() ||
              !languageSelectionValid ||
              Boolean(duplicateSession)}
            class="primary disabled:opacity-40"
            >{creating
              ? 'Creating…'
              : duplicateSession
                ? 'Choose an option above'
                : 'Create project'}
            <ArrowRight size={16} /></button
          >{/if}
      </footer>{/if}
  </section>
</div>

<style>
  .choice {
    display: flex;
    min-height: 11rem;
    flex-direction: column;
    align-items: flex-start;
    gap: 0.7rem;
    border: 1px solid var(--line);
    border-radius: 1.25rem;
    padding: 1.3rem;
    text-align: left;
  }
  .choice:hover,
  .source-choice.active {
    border-color: var(--accent);
    background: var(--accent-soft);
  }
  .choice :global(svg) {
    color: var(--accent);
  }
  .choice span,
  .option small {
    color: var(--muted);
    font-size: 0.8125rem;
    line-height: 1.5;
  }
  .source-choice {
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 0.45rem;
    border: 1px solid var(--line);
    border-radius: 0.8rem;
    padding: 0.75rem;
    font-size: 0.8rem;
    font-weight: 650;
  }
  .option {
    display: flex;
    align-items: flex-start;
    gap: 0.75rem;
    border: 1px solid var(--line);
    border-radius: 1rem;
    padding: 1rem;
  }
  .option input {
    margin-top: 0.2rem;
    width: 1rem;
    height: 1rem;
    accent-color: var(--accent);
  }
  .option strong,
  .option small {
    display: block;
  }
  .primary {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    border-radius: 0.75rem;
    background: var(--action-bg);
    padding: 0.7rem 1rem;
    color: white;
    font-size: 0.85rem;
    font-weight: 700;
  }
  .primary:hover {
    background: var(--action-hover);
  }
</style>
