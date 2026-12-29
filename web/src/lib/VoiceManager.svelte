<script lang="ts">
  import { LANGUAGE_OPTIONS } from './settings-fields';
  import { voiceLanguageName } from './voice-presentation';
  import { voiceCategories, type VoiceCategory } from './generation-controls';
  import { sttLanguageProblem } from './stt-language-policy';
  import { selectableTtsServices } from './tts-provider-policy';
  import { errorMessage } from './errors';
  import { createAudioRecorder, openMicrophone } from './audio-recorder';
  import { page } from '$app/state';
  import {
    ArrowLeft,
    AudioLines,
    CheckCircle2,
    CircleAlert,
    CloudUpload,
    Library,
    Link2,
    LoaderCircle,
    Mic,
    Pencil,
    Play,
    Plus,
    Save,
    Settings2,
    Square,
    Trash2,
    Unlink,
    Volume2,
    WandSparkles
  } from '@lucide/svelte';
  import { diagnosticsApi, speechServiceApi, voiceApi } from './admin-api';
  import type {
    RuntimeCapabilities,
    TtsService,
    VoiceRecord,
    VoiceProviderRegistration
  } from './api-models';
  import { jobApi } from './domain-api';
  import { onDestroy, onMount } from 'svelte';
  import DialogError from './DialogError.svelte';
  import ChoiceDialog from './ChoiceDialog.svelte';
  import GuidedTour from './GuidedTour.svelte';
  import SettingsModal from './SettingsModal.svelte';
  import PrebuiltVoiceLibrary from './PrebuiltVoiceLibrary.svelte';
  import VoiceDesignDialog from './VoiceDesignDialog.svelte';
  import ReferenceAudioImport from './ReferenceAudioImport.svelte';
  import { modalFocus } from './modal-focus';
  import type { SpeechCatalogueScope } from './speech-catalogue-api';

  type Voice = VoiceRecord;
  type Sample = {
    id: string;
    artifact_id: string;
    transcript?: string;
    transcript_language?: string;
    transcript_reviewed: boolean;
    file_status?: 'ready' | 'missing' | 'unsafe';
    available?: boolean;
    voice_revision?: number;
  };

  let {
    onback,
    initialView,
    initialService = '',
    initialVoice = '',
    embedded = false,
    detailOnly = false,
    focused = false,
    profileManaged = false,
    referencesOnly = false,
    workspaceId,
    sessionId,
    canEdit = false,
    onvoicepublished
  }: {
    onback: () => void;
    initialView?: 'references' | 'prebuilt';
    initialService?: string;
    initialVoice?: string;
    embedded?: boolean;
    detailOnly?: boolean;
    focused?: boolean;
    profileManaged?: boolean;
    referencesOnly?: boolean;
    workspaceId?: string;
    sessionId?: string;
    canEdit?: boolean;
    onvoicepublished?: (providerVoiceId: string) => void;
  } = $props();
  let activeView = $state<'references' | 'prebuilt'>('references');
  const scope: SpeechCatalogueScope = $derived({ workspaceId, sessionId });
  let alive = true;
  let voiceRequest = 0;
  const explicitService = $derived(
    initialService || page.url.searchParams.get('service') || ''
  );
  let selectedProviderService = $state('');
  let voices = $state<Voice[]>([]);
  let selected = $state<Voice | null>(null);
  let samples = $state<Sample[]>([]);
  let sampleRequest = 0;
  let voiceSelection = 0;
  let capabilities = $state<RuntimeCapabilities>({});
  let ttsServices = $state<TtsService[]>([]);
  let error = $state('');
  let notice = $state('');
  let newName = $state('');
  let referenceSearch = $state('');
  const referenceVoices = $derived.by(() => {
    const search = referenceSearch.toLowerCase();
    return voices.filter(
      (voice) =>
        (!focused || !voice.bundled) &&
        `${voice.name} ${voice.language ?? ''}`.toLowerCase().includes(search)
    );
  });
  let pickerOpen = $state(true);
  let newNameInput = $state<HTMLInputElement>();
  let sampleUploadInput = $state<HTMLInputElement>();
  let nameRequired = $state(false);
  let enginePreference = $state('auto');
  let creatingVoice = $state(false);
  let computeBackend = $state('auto');
  let modelQuantization = $state('f16');
  let vadEnabled = $state(true);
  let vadThreshold = $state(0.5);
  let transcripts = $state<Record<string, string>>({});
  let devices = $state<MediaDeviceInfo[]>([]);
  let deviceId = $state('');
  let microphoneReady = $state(false);
  let checkingMicrophone = $state(false);
  let recorder = $state<MediaRecorder | null>(null);
  let activeStream: MediaStream | null = null;
  let chunks: Blob[] = [];
  // Counts up when a recording begins or is dropped, so that a microphone that
  // opens too late does not record for another voice.
  let recordingAttempt = 0;
  let recording = $state(false);
  let starting = $state(false);
  let stopping = $state(false);
  let seconds = $state(0);
  let timer: number | undefined;
  let recordingBlob = $state<Blob | null>(null);
  let recordingUrl = $state('');
  let savingRecording = $state(false);
  let cleanupNoise = $state(false);
  let recordingJobId = $state<string | null>(null);
  let cancelingRecording = $state(false);
  let saveRecordingAborted = false;
  // Intent vs outcome: saveRecordingAborted records that Cancel was pressed.
  // saveCancelError records a failed server-cancel call so the save loop can
  // report it truthfully instead of claiming the save was canceled.
  let saveCancelError = '';
  // Uncertain-save tracking: voice/denoise for the in-flight job so a retry
  // after a polling timeout re-checks the same job instead of uploading a
  // duplicate. Cleared together with recordingJobId once the outcome is known
  // or the local recording is explicitly replaced/discarded.
  let pendingSaveVoiceId: string | null = null;
  let pendingSaveDenoise = false;
  // What to do once the person has decided about an unsaved recording or
  // transcript of the voice shown.
  let pendingLeave = $state<{ action: () => void } | null>(null);
  let playbackAudio: HTMLAudioElement;
  let playingKey = $state('');
  let tourOpen = $state(false);
  let sttSettingsOpen = $state(false);
  let transcribing = $state<Record<string, boolean>>({});
  let transcribingMissing = $state(false);
  let publishing = $state(false);
  let uploadingSample = $state(false);
  let removingProviders = $state<Record<string, boolean>>({});
  let deleteDialogOpen = $state(false);
  let deleteError = $state('');
  let deleteProviderSelection = $state<Record<string, boolean>>({});
  let editingVoice = $state(false);
  let savingVoice = $state(false);
  let deletingVoice = $state(false);
  let deletingSamples = $state<Record<string, boolean>>({});
  let replacingSamples = $state<Record<string, boolean>>({});
  let editName = $state('');
  let editLanguage = $state('');
  let editDescription = $state('');
  let editCategory = $state<VoiceCategory>('unspecified');
  let voiceDesignOpen = $state(false);
  let referenceImportOpen = $state(false);
  let designInitialVoiceId = $state('');

  const tourSteps = [
    {
      section: 'Voices',
      title: 'References stay reviewable',
      body: 'Each voice can contain multiple playable samples and an editable, explicitly reviewed transcript.'
    },
    {
      section: 'Recording',
      title: 'Record in the browser',
      body: 'Microphone access is requested only when you enable recording. Preview locally, then save; FFmpeg normalizes the sample to mono PCM WAV.'
    },
    {
      section: 'Transcription',
      title: 'Local STT is optional',
      body: 'CrispASR runs Whisper, Parakeet, or native-speaker MOSS and retains word timing metadata. Nothing is saved until you review it.'
    }
  ];
  // Browsers offer the microphone only over HTTPS and on localhost.
  const microphoneBlocked = !globalThis.isSecureContext;
  const canTranscribe = $derived(Boolean(capabilities?.stt?.crispasr));
  const canRecord = $derived(
    Boolean(
      canEdit &&
      workspaceId &&
      capabilities?.ffmpeg?.available &&
      capabilities?.recording?.browser_media_recorder !== false
    )
  );
  const cloningProviders = $derived(
    selectableTtsServices(
      ttsServices,
      explicitService || selectedProviderService
    ).filter((service) => service.supports_voice_cloning === true)
  );
  const requestedService = $derived(
    explicitService ||
      selectedProviderService ||
      (cloningProviders.length === 1 ? cloningProviders[0].id : '')
  );
  $effect(() => {
    if (
      !explicitService &&
      cloningProviders.length === 1 &&
      !selectedProviderService
    )
      selectedProviderService = cloningProviders[0].id;
  });
  // Pre-built-only commercial services (Vertex, Gemini, OpenAI) must never
  // offer the reference-upload flow: those APIs do not clone voices.
  const providerTarget = $derived(
    ttsServices.find(
      (service) =>
        service.id === requestedService &&
        service.supports_voice_cloning === true
    )
  );
  const providerRegistration = $derived(
    selected?.metadata_json?.providers?.[providerTarget?.id ?? '']
  );
  const isLinkedRegistration = (
    registration: VoiceProviderRegistration | undefined,
    service?: TtsService
  ) =>
    registration?.resource_kind === 'linked_reference' ||
    service?.adapter === 'audio_cpp';
  // audio.cpp reads the sample itself, and refuses one over its limit only
  // when the first passage is spoken.
  const tooLong = $derived.by(() => {
    const seconds = selected?.preferred_sample_duration_seconds ?? 0;
    const limit = selected?.sample_seconds_limits?.audio_cpp;
    return limit && seconds > limit ? { seconds, limit } : null;
  });
  const clock = (seconds: number) =>
    `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, '0')}`;
  // A voice whose creation Google never confirmed, or refused before 0.22.
  const designWarning = $derived.by(() => {
    const design = selected?.metadata_json?.google_voice_design as
      { state?: string; warning?: string } | undefined;
    return design?.state === 'uncertain' || design?.state === 'rejected'
      ? (design.warning ?? '')
      : '';
  });
  const providerUsesLinkedReferences = $derived(
    isLinkedRegistration(providerRegistration, providerTarget)
  );
  const providerNeedsReviewedTranscript = $derived(
    providerTarget?.voice_reference_text === 'required' &&
      !selected?.preferred_sample_transcript_reviewed
  );
  const providerRegistrations = $derived(
    Object.entries(selected?.metadata_json?.providers ?? {}).map(
      ([serviceId, registration]) => ({
        serviceId,
        registration: registration as VoiceProviderRegistration,
        service: ttsServices.find((item) => item.id === serviceId)
      })
    )
  );
  const transcribingCount = $derived(
    Object.values(transcribing).filter(Boolean).length
  );
  const sampleLanguage = $derived(selected?.language || 'auto');
  const automaticEngine = $derived(
    sttLanguageProblem(capabilities, 'parakeet', sampleLanguage)
      ? 'whisper'
      : 'parakeet'
  );
  const engine = $derived(
    enginePreference === 'auto' ? automaticEngine : enginePreference
  );
  $effect(() => {
    chooseSttEngine();
  });

  const sampleLanguageProblem = $derived(
    sttLanguageProblem(capabilities, engine, sampleLanguage)
  );

  const sttModelLabel = (
    modelId: 'whisper' | 'parakeet' | 'moss',
    label: string
  ) => {
    const info = capabilities?.stt?.models?.[modelId] ?? {};
    return `${label}${info.installed ? ' · ready' : ' · model setup may be needed'}`;
  };

  const sttEngineName = () =>
    engine === 'moss' ? 'MOSS' : engine === 'parakeet' ? 'Parakeet' : 'Whisper';

  function chooseSttEngine() {
    modelQuantization = String(
      capabilities?.stt?.models?.[engine]?.precision ??
        (engine === 'moss' ? 'q8_0' : 'f16')
    );
    if (engine === 'moss') vadEnabled = false;
  }

  function report(caught: unknown, prefix = '') {
    error = `${prefix}${errorMessage(caught)}`;
    notice = '';
  }

  const recordingUnsaved = $derived(
    starting || recording || stopping || recordingBlob !== null
  );
  const transcriptsUnsaved = $derived(
    samples.some(
      (sample) =>
        transcripts[sample.id] !== undefined &&
        transcripts[sample.id] !== (sample.transcript ?? '')
    )
  );

  /** A recording or a corrected transcript exists only in this component. */
  export function hasUnsaved() {
    return recordingUnsaved || transcriptsUnsaved;
  }

  function leaveVoice(action: () => void) {
    if (hasUnsaved()) pendingLeave = { action };
    else action();
  }

  function closeMicrophone() {
    activeStream?.getTracks().forEach((track) => track.stop());
    activeStream = null;
  }

  /** Stop at once, without waiting for the browser to hand over the audio. */
  function dropRecorder() {
    ++recordingAttempt;
    if (recorder) {
      recorder.ondataavailable = null;
      recorder.onstop = null;
      if (recorder.state !== 'inactive') recorder.stop();
    }
    recorder = null;
    if (timer) window.clearInterval(timer);
    timer = undefined;
    closeMicrophone();
    starting = false;
    recording = false;
    stopping = false;
  }

  function discardUnsaved() {
    dropRecorder();
    clearRecording();
    transcripts = Object.fromEntries(
      samples.map((sample) => [sample.id, sample.transcript ?? ''])
    );
    notice = '';
  }

  async function loadVoices() {
    const request = ++voiceRequest;
    const result = await voiceApi.list<Voice>(scope);
    if (!alive || request !== voiceRequest) return;
    voices = result.items;
    if (selected)
      selected = voices.find((voice) => voice.id === selected?.id) ?? null;
  }

  async function choose(voice: Voice) {
    const sameVoice = selected?.id === voice.id;
    const request = ++sampleRequest;
    error = '';
    if (!sameVoice) {
      notice = '';
      ++voiceSelection;
      stopPlayback();
      samples = [];
      transcripts = {};
    }
    selected = voice;
    pickerOpen = false;
    editingVoice = false;
    editName = voice.name;
    editLanguage = voice.language ?? '';
    editDescription = voice.description ?? '';
    editCategory =
      (voice.metadata_json?.voice_category as VoiceCategory) ?? 'unspecified';
    try {
      const result = await voiceApi.samples<Sample>(voice.id, workspaceId);
      if (request !== sampleRequest || selected?.id !== voice.id) return;
      const previous = new Map(samples.map((sample) => [sample.id, sample]));
      // Read drafts when the response arrives: typing during a refresh belongs
      // to the user too. A replacement artifact starts a new transcript.
      transcripts = Object.fromEntries(
        result.items.map((sample) => {
          const old = previous.get(sample.id);
          const draft = transcripts[sample.id];
          const dirty =
            old?.artifact_id === sample.artifact_id &&
            draft !== undefined &&
            draft !== (old.transcript ?? '');
          return [sample.id, dirty ? draft : (sample.transcript ?? '')];
        })
      );
      if (
        playingKey &&
        playingKey !== 'recording' &&
        !result.items.some(
          (sample) =>
            sample.id === playingKey &&
            sample.available !== false &&
            sample.artifact_id === previous.get(sample.id)?.artifact_id
        )
      )
        stopPlayback();
      samples = result.items;
    } catch (caught) {
      if (request === sampleRequest && selected?.id === voice.id) throw caught;
    }
  }

  async function createVoice() {
    if (creatingVoice || !canEdit || !workspaceId) return;
    if (!newName.trim()) {
      nameRequired = true;
      newNameInput?.focus();
      return;
    }
    nameRequired = false;
    if (hasUnsaved()) {
      leaveVoice(() => void createVoice());
      return;
    }
    error = '';
    creatingVoice = true;
    try {
      const voice = await voiceApi.create<Voice>(
        {
          name: newName.trim()
        },
        workspaceId
      );
      if (!alive) return;
      newName = '';
      await loadVoices();
      await choose(voice);
    } catch (caught) {
      report(caught);
    } finally {
      creatingVoice = false;
    }
  }

  function openVoiceDesigner(voiceId = '') {
    if (!canEdit || !workspaceId) return;
    designInitialVoiceId = voiceId;
    voiceDesignOpen = true;
    error = '';
    notice = '';
  }

  async function designedVoiceSaved(
    voiceId: string,
    providerVoiceId?: string,
    warning?: string,
    serviceId = 'audio_cpp'
  ) {
    const savedNotice =
      warning ??
      (providerVoiceId
        ? 'Designed sample saved with its reviewed transcript and linked to audio.cpp.'
        : 'Designed sample saved with its reviewed transcript.');
    try {
      await loadVoices();
      const voice = voices.find((item) => item.id === voiceId);
      // An unsaved recording stays with the voice it was made for.
      if (voice && (voice.id === selected?.id || !hasUnsaved()))
        await choose(voice);
      notice = savedNotice;
    } catch (caught) {
      notice = `${savedNotice} The library could not refresh automatically: ${errorMessage(caught)}`;
    }
    if (providerVoiceId && serviceId === 'audio_cpp')
      onvoicepublished?.(providerVoiceId);
  }

  async function saveVoice() {
    if (
      !selected ||
      selected.bundled ||
      savingVoice ||
      !editName.trim() ||
      !canEdit ||
      !workspaceId
    )
      return;
    const voice = selected;
    const selection = voiceSelection;
    const draft = {
      name: editName,
      language: editLanguage,
      description: editDescription,
      category: editCategory
    };
    savingVoice = true;
    error = '';
    try {
      const updated = await voiceApi.update<Voice>(
        voice.id,
        voice.revision,
        {
          name: draft.name.trim(),
          language: draft.language.trim() || null,
          description: draft.description.trim() || null,
          voice_category: draft.category
        },
        workspaceId
      );
      await loadVoices();
      if (selection !== voiceSelection || selected?.id !== voice.id) return;
      const newerEdits =
        editingVoice &&
        (editName !== draft.name ||
          editLanguage !== draft.language ||
          editDescription !== draft.description ||
          editCategory !== draft.category);
      if (newerEdits) {
        selected = updated;
        notice = 'Voice details saved. Your newer edits are still unsaved.';
      } else {
        notice = 'Voice details saved.';
        await choose(updated);
      }
    } catch (caught) {
      if (selection === voiceSelection && selected?.id === voice.id)
        report(caught);
    } finally {
      savingVoice = false;
    }
  }

  async function changeVoiceLanguage(input: HTMLSelectElement) {
    if (
      !selected ||
      selected.bundled ||
      savingVoice ||
      !canEdit ||
      !workspaceId
    )
      return;
    const voice = selected;
    const selection = voiceSelection;
    const value = input.value;
    savingVoice = true;
    error = '';
    try {
      const updated = await voiceApi.update<Voice>(
        voice.id,
        voice.revision,
        {
          language: value
        },
        workspaceId
      );
      voices = voices.map((item) => (item.id === updated.id ? updated : item));
      if (selection !== voiceSelection || selected?.id !== voice.id) return;
      selected = updated;
      editLanguage = updated.language ?? '';
      enginePreference = 'auto';
      notice = 'Voice language saved.';
    } catch (caught) {
      if (selection === voiceSelection && selected?.id === voice.id) {
        input.value = selected.language || 'auto';
        report(caught);
      }
    } finally {
      savingVoice = false;
    }
  }

  function requestDeleteVoice() {
    if (!selected || selected.bundled || deletingVoice || !canEdit) return;
    deleteProviderSelection = Object.fromEntries(
      providerRegistrations.map(({ serviceId }) => [serviceId, false])
    );
    deleteError = '';
    deleteDialogOpen = true;
  }

  async function removeProviderCopy(
    serviceId: string,
    announce = true
  ): Promise<boolean> {
    if (!selected || !canEdit || !workspaceId || removingProviders[serviceId])
      return false;
    const voiceId = selected.id;
    const workspace = workspaceId;
    const selection = voiceSelection;
    const current = () =>
      alive &&
      workspaceId === workspace &&
      selection === voiceSelection &&
      selected?.id === voiceId;
    const service = ttsServices.find((item) => item.id === serviceId);
    const linked = isLinkedRegistration(
      selected.metadata_json?.providers?.[serviceId],
      service
    );
    removingProviders = { ...removingProviders, [serviceId]: true };
    try {
      const job = await voiceApi.unpublish(
        voiceId,
        serviceId,
        selected.revision,
        workspace
      );
      await waitJob(job.id);
      if (!current()) return false;
      await loadVoices();
      if (!current()) return false;
      if (selected) await choose(selected);
      if (!current()) return false;
      if (announce)
        notice = linked
          ? `${service?.name ?? serviceId} reference link removed.`
          : `${service?.name ?? serviceId} provider copy removed.`;
      return true;
    } finally {
      const next = { ...removingProviders };
      delete next[serviceId];
      removingProviders = next;
    }
  }

  async function removeProvider(serviceId: string) {
    if (!selected || !canEdit || !workspaceId) return;
    const voiceId = selected.id;
    const workspace = workspaceId;
    const selection = voiceSelection;
    const service = ttsServices.find((item) => item.id === serviceId);
    const registration = selected?.metadata_json?.providers?.[serviceId];
    const linked = isLinkedRegistration(registration, service);
    if (
      !window.confirm(
        linked
          ? `Unlink this local reference from ${service?.name ?? serviceId}? Existing generated audio will remain, but future generation cannot use the link until you add it again.`
          : `Remove this managed voice copy from ${service?.name ?? serviceId}? Existing generated audio will remain, but future generation with this provider voice will stop working until it is uploaded again.`
      )
    )
      return;
    error = '';
    try {
      await removeProviderCopy(serviceId);
    } catch (caught) {
      if (
        alive &&
        workspaceId === workspace &&
        selection === voiceSelection &&
        selected?.id === voiceId
      )
        report(caught, 'Could not remove the provider copy: ');
    }
  }

  async function deleteVoice() {
    if (
      !selected ||
      selected.bundled ||
      deletingVoice ||
      !canEdit ||
      !workspaceId
    )
      return;
    deletingVoice = true;
    const voiceId = selected.id;
    const workspace = workspaceId;
    const selection = voiceSelection;
    const current = () =>
      alive &&
      workspaceId === workspace &&
      selection === voiceSelection &&
      selected?.id === voiceId;
    deleteError = '';
    try {
      for (const serviceId of Object.keys(deleteProviderSelection).filter(
        (id) => deleteProviderSelection[id]
      )) {
        if (!current() || !(await removeProviderCopy(serviceId, false))) return;
      }
      if (!current()) return;
      if (!selected) throw new Error('The local voice is no longer available.');
      await voiceApi.delete(voiceId, selected.revision, workspace);
      if (!current()) return;
      stopPlayback();
      selected = null;
      samples = [];
      deleteDialogOpen = false;
      notice = 'Voice and its managed local samples were deleted.';
      await loadVoices();
    } catch (caught) {
      if (current())
        deleteError = `The voice was not deleted. ${errorMessage(caught)}`;
    } finally {
      deletingVoice = false;
    }
  }

  async function refreshMicrophones(requestAccess = false) {
    // Nobody asked for the microphone yet, so its absence is no error.
    if (!requestAccess && !navigator.mediaDevices?.enumerateDevices) return;
    error = '';
    checkingMicrophone = true;
    try {
      if (!navigator.mediaDevices?.enumerateDevices || !window.MediaRecorder) {
        throw new Error('This browser does not expose microphone recording.');
      }
      if (requestAccess) {
        if (!window.isSecureContext)
          throw new Error(
            'Microphone access requires HTTPS or a local browser project.'
          );
        const stream = await navigator.mediaDevices.getUserMedia({
          audio: true
        });
        stream.getTracks().forEach((track) => track.stop());
        microphoneReady = true;
      }
      devices = (await navigator.mediaDevices.enumerateDevices()).filter(
        (device) => device.kind === 'audioinput'
      );
      if (!devices.some((device) => device.deviceId === deviceId))
        deviceId = devices[0]?.deviceId ?? '';
      if (requestAccess && !devices.length)
        throw new Error('No microphone input was found.');
      if (requestAccess)
        notice = `${devices.length} microphone${devices.length === 1 ? '' : 's'} available.`;
    } catch (caught) {
      microphoneReady = false;
      report(caught, 'Microphone unavailable: ');
    } finally {
      checkingMicrophone = false;
    }
  }

  function clearRecording() {
    if (playingKey === 'recording') stopPlayback();
    if (recordingUrl) URL.revokeObjectURL(recordingUrl);
    recordingUrl = '';
    recordingBlob = null;
    chunks = [];
    // A replaced/discarded local recording no longer matches a previously
    // uncertain job, so a later Save must not resume polling it as a retry.
    pendingSaveVoiceId = null;
  }

  async function startRecording() {
    if (!canRecord || starting || recording || stopping || savingRecording)
      return;
    error = '';
    notice = '';
    starting = true;
    stopPlayback();
    clearRecording();
    const attempt = ++recordingAttempt;
    const dropped = () => !alive || attempt !== recordingAttempt;
    try {
      const stream = await openMicrophone(deviceId);
      if (dropped()) {
        stream.getTracks().forEach((track) => track.stop());
        return;
      }
      activeStream = stream;
      microphoneReady = true;
      await refreshMicrophones(false);
      if (dropped()) return;
      const next = createAudioRecorder(stream);
      chunks = [];
      next.ondataavailable = (event) => {
        if (event.data.size) chunks.push(event.data);
      };
      next.onerror = (event) =>
        report(
          (event as Event & { error?: DOMException }).error ??
            new Error('The browser recorder failed.')
        );
      next.onstop = () => {
        if (timer) window.clearInterval(timer);
        timer = undefined;
        closeMicrophone();
        const type = next.mimeType || chunks[0]?.type || 'audio/webm';
        const blob = new Blob(chunks, { type });
        if (!blob.size) {
          report(
            new Error(
              'The browser returned an empty recording. Please try another microphone.'
            )
          );
        } else {
          recordingBlob = blob;
          recordingUrl = URL.createObjectURL(blob);
          notice = 'Recording ready to preview. It is not saved yet.';
        }
        recording = false;
        stopping = false;
        recorder = null;
      };
      next.start(250);
      recorder = next;
      recording = true;
      seconds = 0;
      timer = window.setInterval(() => (seconds += 1), 1000);
    } catch (caught) {
      if (dropped()) return;
      closeMicrophone();
      recording = false;
      stopping = false;
      report(caught, 'Could not start recording: ');
    } finally {
      if (!dropped()) starting = false;
    }
  }

  function stopRecording() {
    if (!recorder || recorder.state === 'inactive') return;
    stopping = true;
    recorder.requestData();
    recorder.stop();
  }

  function discard() {
    if (recording || stopping || savingRecording) return;
    stopPlayback();
    clearRecording();
    notice = '';
  }

  async function saveRecording() {
    if (
      !selected ||
      selected.bundled ||
      !recordingBlob ||
      savingRecording ||
      !canEdit ||
      !workspaceId
    )
      return;
    // A previous attempt may have timed out while its job kept running. Its
    // ID is retained, so resume by re-checking that exact job instead of
    // starting a duplicate upload.
    const resumingUncertain =
      recordingJobId !== null && pendingSaveVoiceId !== null;
    const voiceId =
      resumingUncertain && pendingSaveVoiceId
        ? pendingSaveVoiceId
        : selected.id;
    const expectedRevision = selected.revision;
    const blob = recordingBlob;
    const denoise = resumingUncertain ? pendingSaveDenoise : cleanupNoise;
    savingRecording = true;
    saveRecordingAborted = false;
    saveCancelError = '';
    cancelingRecording = false;
    error = '';
    notice = resumingUncertain
      ? 'Checking the previous save job before retrying. No duplicate upload was started.'
      : denoise
        ? 'Cleaning background noise on the job worker. The model downloads once on first use and stays on this machine.'
        : '';
    let jobId: string | null = resumingUncertain ? recordingJobId : null;
    if (!resumingUncertain) {
      const body = new FormData();
      const extension = blob.type.includes('ogg')
        ? 'ogg'
        : blob.type.includes('mp4')
          ? 'm4a'
          : 'webm';
      body.set('file', blob, `recording.${extension}`);
      body.set('expected_revision', String(expectedRevision));
      if (denoise) body.set('noise_reduction', 'deepfilternet2');
      try {
        const job = await voiceApi.uploadSample(
          voiceId,
          expectedRevision,
          body,
          workspaceId
        );
        jobId = job.id;
        recordingJobId = job.id;
        pendingSaveVoiceId = voiceId;
        pendingSaveDenoise = denoise;
        if (saveRecordingAborted) {
          // Cancel arrived while the upload was still in flight, so there
          // was no job ID to cancel yet. Cancel the exact returned job now
          // that it is known instead of pretending the save already stopped.
          try {
            await jobApi.cancel(jobId);
          } catch (caught) {
            saveCancelError = errorMessage(caught);
          }
        }
      } catch (caught) {
        recordingJobId = null;
        pendingSaveVoiceId = null;
        report(caught);
        savingRecording = false;
        cancelingRecording = false;
        return;
      }
    }
    const pollingJobId = jobId as string;
    try {
      await waitJob(pollingJobId);
      if (!alive) return;
      recordingJobId = null;
      pendingSaveVoiceId = null;
      clearRecording();
      await loadVoices();
      if (!alive) return;
      const refreshed = voices.find((voice) => voice.id === voiceId) ?? null;
      if (refreshed && selected?.id === voiceId) {
        await choose(refreshed);
        if (!alive) return;
        if (!(await maybePublishRequestedVoice()))
          notice =
            saveRecordingAborted || saveCancelError
              ? 'The save finished before the cancellation could stop it.'
              : providerNeedsReviewedTranscript
                ? `The sample is ready. Review its transcript before using it with ${providerTarget?.name ?? 'this provider'}.`
                : denoise
                  ? 'The cleaned voice sample was saved. The original upload is preserved with it; play the saved sample below to compare.'
                  : 'The normalized voice sample was saved.';
      } else if (refreshed) {
        notice = denoise
          ? `The cleaned sample was saved to ${refreshed.name}.`
          : `The sample was saved to ${refreshed.name}.`;
      } else {
        notice = 'The sample was saved, but the voice is no longer available.';
      }
    } catch (caught) {
      const message = errorMessage(caught);
      if (message.includes('still running')) {
        // Outcome uncertain: the job may still complete server-side. Keep
        // the job ID so the next Save re-checks it, keep the raw recording
        // for retry, and point at Activity instead of inviting a blind retry.
        error = `${message} Your recording is still available locally.`;
      } else if (
        saveRecordingAborted &&
        !saveCancelError &&
        /cancel|interrupt/i.test(message)
      ) {
        // The server confirmed the cancellation; only now is it honest to
        // say the save was canceled. The raw recording stays for retry.
        error = '';
        notice = 'Save canceled. Your recording is still available locally.';
        recordingJobId = null;
        pendingSaveVoiceId = null;
      } else if (saveRecordingAborted && saveCancelError) {
        // The cancel call itself failed: never report a clean cancellation.
        report(
          new Error(
            `Cancel failed: ${saveCancelError} The save then ended with: ${message} Your recording is still available locally. Check Activity & logs for the job outcome.`
          )
        );
        recordingJobId = null;
        pendingSaveVoiceId = null;
      } else {
        // Covers job failures and a cancel request that lost the race in a
        // non-success way: report what the server actually said. The raw
        // recording is retained for retry in all of these paths.
        report(caught);
        recordingJobId = null;
        pendingSaveVoiceId = null;
      }
    } finally {
      savingRecording = false;
      cancelingRecording = false;
    }
  }

  async function cancelSavingRecording() {
    if (!savingRecording || cancelingRecording) return;
    cancelingRecording = true;
    // Record intent only. The save loop cancels the exact job once its ID is
    // known (including when Cancel arrives during the upload) and only
    // reports cancellation after the server confirms it.
    saveRecordingAborted = true;
    try {
      if (recordingJobId) await jobApi.cancel(recordingJobId);
    } catch (caught) {
      // Never swallow this into a false "canceled": the save loop reports
      // the failed cancel truthfully once the job settles.
      saveCancelError = errorMessage(caught);
    }
  }

  async function uploadReference(event: Event) {
    if (
      !selected ||
      selected.bundled ||
      uploadingSample ||
      !canEdit ||
      !workspaceId
    )
      return;
    const workspace = workspaceId;
    const voiceId = selected.id;
    const current = () =>
      alive && workspaceId === workspace && selected?.id === voiceId;
    const input = event.currentTarget as HTMLInputElement;
    const file = input.files?.[0];
    if (!file) return;
    const body = new FormData();
    body.set('file', file);
    body.set('expected_revision', String(selected.revision));
    error = '';
    uploadingSample = true;
    try {
      const job = await voiceApi.uploadSample(
        voiceId,
        selected.revision,
        body,
        workspace
      );
      await waitJob(job.id);
      if (!current()) return;
      await loadVoices();
      if (!current()) return;
      if (selected) await choose(selected);
      if (!(await maybePublishRequestedVoice()))
        notice = providerNeedsReviewedTranscript
          ? `The sample is ready. Review its transcript before using it with ${providerTarget?.name ?? 'this provider'}.`
          : 'Voice sample saved.';
    } catch (caught) {
      if (current()) report(caught);
    } finally {
      uploadingSample = false;
      input.value = '';
    }
  }

  async function replaceReference(sample: Sample, event: Event) {
    if (
      !selected ||
      selected.bundled ||
      replacingSamples[sample.id] ||
      !canEdit ||
      !workspaceId
    )
      return;
    const workspace = workspaceId;
    const voiceId = selected.id;
    const current = () =>
      alive && workspaceId === workspace && selected?.id === voiceId;
    const input = event.currentTarget as HTMLInputElement;
    const file = input.files?.[0];
    if (!file) return;
    const body = new FormData();
    body.set('file', file);
    replacingSamples = { ...replacingSamples, [sample.id]: true };
    error = '';
    try {
      const job = await voiceApi.replaceSample(
        voiceId,
        sample.id,
        selected.revision,
        body,
        workspace
      );
      await waitJob(job.id);
      if (!current()) return;
      await loadVoices();
      if (!current()) return;
      if (selected) await choose(selected);
      if (!(await maybePublishRequestedVoice()))
        notice =
          'Reference audio replaced. Review or transcribe its new transcript.';
    } catch (caught) {
      if (current()) report(caught);
    } finally {
      const next = { ...replacingSamples };
      delete next[sample.id];
      replacingSamples = next;
      input.value = '';
    }
  }

  async function deleteSample(sample: Sample) {
    if (
      !selected ||
      selected.bundled ||
      deletingSamples[sample.id] ||
      !canEdit ||
      !workspaceId
    )
      return;
    if (!window.confirm('Delete this local reference sample?')) return;
    deletingSamples = { ...deletingSamples, [sample.id]: true };
    error = '';
    try {
      await voiceApi.deleteSample(
        selected.id,
        sample.id,
        selected.revision,
        workspaceId
      );
      if (playingKey === sample.id) stopPlayback();
      notice = 'Reference sample deleted.';
      await loadVoices();
      if (selected) await choose(selected);
    } catch (caught) {
      report(caught);
    } finally {
      const next = { ...deletingSamples };
      delete next[sample.id];
      deletingSamples = next;
    }
  }

  async function waitJob(id: string) {
    for (let attempt = 0; attempt < 240; attempt += 1) {
      const job = await jobApi.get(id);
      if (job.status === 'succeeded') return job;
      if (['failed', 'canceled', 'interrupted'].includes(job.status))
        throw new Error(
          [
            job.error_message || `Job ${job.status}`,
            job.external_effect?.state === 'completed' &&
            job.external_effect.binding_state === 'not_applied'
              ? 'The provider completed the operation, but the local voice was not changed. Its receipt is saved in Activity & logs. Check the provider before trying again.'
              : ['dispatching', 'uncertain'].includes(
                    job.external_effect?.state ?? ''
                  )
                ? 'The provider outcome is uncertain. Check the provider before trying again; this job will not repeat the request.'
                : ''
          ]
            .filter(Boolean)
            .join(' ')
        );
      await new Promise((resolve) => setTimeout(resolve, 500));
    }
    throw new Error(
      `The operation is still running as job ${id}. Check Activity & logs before retrying.`
    );
  }

  async function transcribe(sample: Sample) {
    if (!selected || !canEdit || !workspaceId || transcribing[sample.id])
      return;
    if (sampleLanguageProblem) {
      error = sampleLanguageProblem;
      return;
    }
    error = '';
    const voiceId = selected.id;
    const workspace = workspaceId;
    const selection = voiceSelection;
    const draft = transcripts[sample.id];
    const currentSample = () =>
      alive &&
      workspaceId === workspace &&
      selection === voiceSelection &&
      selected?.id === voiceId &&
      samples.some(
        (item) =>
          item.id === sample.id && item.artifact_id === sample.artifact_id
      );
    transcribing = { ...transcribing, [sample.id]: true };
    notice = `Transcribing sample with ${sttEngineName()}…`;
    try {
      const job = await voiceApi.transcribeSample(
        voiceId,
        sample.id,
        {
          stt_engine: engine,
          stt_backend: engine,
          stt_compute_backend: computeBackend,
          stt_model_quantization: modelQuantization,
          stt_language: sampleLanguage,
          moss_max_chunk_seconds: 120,
          moss_vad_enabled: engine === 'moss' ? vadEnabled : false,
          moss_ctc_alignment_enabled: true,
          moss_ctc_padding_seconds: 0.5,
          crispasr_vad_enabled: vadEnabled,
          crispasr_vad_threshold: vadThreshold
        },
        workspace
      );
      const completed = await waitJob(job.id);
      if (!currentSample()) return;
      if (transcripts[sample.id] === draft) {
        transcripts[sample.id] = String(
          completed.result_json?.transcript ?? ''
        );
        notice =
          'Transcript ready for review. Save it when the text is correct.';
      } else {
        notice =
          'Transcription finished. Your newer transcript edits were kept.';
      }
    } catch (caught) {
      if (currentSample()) report(caught);
    } finally {
      const next = { ...transcribing };
      delete next[sample.id];
      transcribing = next;
    }
  }

  async function transcribeMissing() {
    if (!selected || !canEdit || !workspaceId || transcribingMissing) return;
    const voiceId = selected.id;
    const selection = voiceSelection;
    transcribingMissing = true;
    try {
      for (const sample of samples.filter(
        (item) => !item.transcript_reviewed
      )) {
        if (selection !== voiceSelection || selected?.id !== voiceId) break;
        await transcribe(sample);
      }
    } finally {
      transcribingMissing = false;
    }
  }

  async function publishVoice() {
    if (
      !selected ||
      !canEdit ||
      !workspaceId ||
      !providerTarget ||
      !samples.length ||
      publishing
    )
      return;
    const voice = selected;
    const provider = providerTarget;
    const linked = providerUsesLinkedReferences;
    const workspace = workspaceId;
    const selection = voiceSelection;
    const current = () =>
      alive &&
      workspaceId === workspace &&
      selection === voiceSelection &&
      selected?.id === voice.id;
    publishing = true;
    error = '';
    notice = linked
      ? `Linking ${voice.name} to ${provider.name}…`
      : `Uploading ${voice.name} to ${provider.name}…`;
    try {
      const job = await voiceApi.publish(
        voice.id,
        provider.id,
        voice.revision,
        workspace
      );
      const completed = await waitJob(job.id);
      if (!current()) return;
      const providerVoiceId = String(
        completed.result_json?.provider_voice_id ?? ''
      );
      if (!providerVoiceId)
        throw new Error(`${provider.name} did not return a voice ID.`);
      await loadVoices();
      if (!current()) return;
      if (selected) await choose(selected);
      if (!current()) return;
      if (completed.external_effect?.binding_state === 'stale') {
        notice = `${voice.name} was uploaded to ${provider.name}, but its reference changed during the upload. Refresh the voice before using this provider copy.`;
        return;
      }
      notice = linked
        ? `${voice.name} is linked to its newest local sample for ${provider.name}.`
        : `${voice.name} is ready in ${provider.name} as “${providerVoiceId}”.`;
      onvoicepublished?.(providerVoiceId);
    } catch (caught) {
      if (current())
        report(
          caught,
          linked
            ? `Could not link the voice to ${provider.name}: `
            : `Could not upload the voice to ${provider.name}: `
        );
    } finally {
      publishing = false;
    }
  }

  async function maybePublishRequestedVoice(): Promise<boolean> {
    if (
      !onvoicepublished ||
      !providerTarget ||
      providerNeedsReviewedTranscript ||
      providerTarget.available === false ||
      !samples.some((sample) => sample.available !== false)
    )
      return false;
    await publishVoice();
    return true;
  }

  async function saveTranscript(sample: Sample) {
    if (
      !selected ||
      !canEdit ||
      !workspaceId ||
      !transcripts[sample.id]?.trim()
    )
      return;
    const voiceId = selected.id;
    const selection = voiceSelection;
    const draft = transcripts[sample.id];
    try {
      const saved = await voiceApi.reviewTranscript<Sample>(
        voiceId,
        sample.id,
        {
          transcript: draft.trim(),
          language: sampleLanguage,
          expected_voice_revision: selected.revision
        },
        workspaceId
      );
      if (!alive || selection !== voiceSelection || selected?.id !== voiceId)
        return;
      // Advance the saved baseline without overwriting a newer local edit.
      if (transcripts[sample.id] === draft)
        transcripts[sample.id] = saved.transcript ?? '';
      samples = samples.map((item) => (item.id === sample.id ? saved : item));
      notice = 'Reviewed transcript saved.';
      await loadVoices();
      if (selection !== voiceSelection || selected?.id !== voiceId) return;
      await choose(selected);
      if (selection !== voiceSelection || selected?.id !== voiceId) return;
      await maybePublishRequestedVoice();
    } catch (caught) {
      if (selection === voiceSelection && selected?.id === voiceId)
        report(caught);
    }
  }

  function stopPlayback() {
    if (playbackAudio) {
      playbackAudio.pause();
      try {
        playbackAudio.currentTime = 0;
      } catch {
        /* not seekable yet */
      }
    }
    playingKey = '';
  }

  async function togglePlayback(key: string, source: string) {
    error = '';
    if (playingKey === key && playbackAudio && !playbackAudio.paused) {
      stopPlayback();
      return;
    }
    stopPlayback();
    try {
      if (playbackAudio.src !== new URL(source, window.location.href).href) {
        playbackAudio.src = source;
        playbackAudio.load();
      }
      await playbackAudio.play();
      playingKey = key;
    } catch (caught) {
      stopPlayback();
      report(caught, 'Playback failed: ');
    }
  }

  onMount(async () => {
    activeView = referencesOnly
      ? 'references'
      : (initialView ??
        (page.url.searchParams.get('view') === 'prebuilt'
          ? 'prebuilt'
          : 'references'));
    try {
      const [capabilityPayload, servicesPayload] = await Promise.all([
        diagnosticsApi.capabilities(),
        speechServiceApi.catalogue(false, scope),
        loadVoices()
      ]);
      if (!alive) return;
      capabilities = capabilityPayload;
      ttsServices = servicesPayload.services ?? [];

      const requestedVoice = voices.find((voice) => voice.id === initialVoice);
      if (requestedVoice) await choose(requestedVoice);
      await refreshMicrophones(false);
    } catch (caught) {
      report(caught);
    }
  });

  onDestroy(() => {
    alive = false;
    ++voiceRequest;
    ++sampleRequest;
    ++voiceSelection;
    dropRecorder();
    stopPlayback();
    if (recordingUrl) URL.revokeObjectURL(recordingUrl);
  });
</script>

{#snippet cropAdvice()}
  {#if tooLong}<div
      class="mb-3 flex flex-wrap items-center gap-3 text-xs text-[var(--warning)]"
    >
      <p class="min-w-0 flex-1">
        This sample is {clock(tooLong.seconds)} long, and audio.cpp takes up to {clock(
          tooLong.limit
        )}. Its models cannot use it; other services may. A clean half minute is
        usually enough.
      </p>
      <button
        type="button"
        onclick={() => (referenceImportOpen = true)}
        disabled={!canEdit || !workspaceId || uploadingSample}
        class="btn btn-sm btn-secondary">Crop it…</button
      >
    </div>{/if}
{/snippet}

{#if pendingLeave}<ChoiceDialog
    title={recordingUnsaved ? 'Discard this recording?' : 'Discard your edits?'}
    description={recordingUnsaved
      ? `The recording for ${selected?.name ?? 'this voice'} has not been saved.`
      : `The changed transcript of ${selected?.name ?? 'this voice'} has not been saved.`}
    cancelLabel="Keep it"
    oncancel={() => (pendingLeave = null)}
    choices={[
      {
        label: 'Discard',
        onselect: () => {
          const leave = pendingLeave?.action;
          pendingLeave = null;
          discardUnsaved();
          leave?.();
        }
      }
    ]}
  />{/if}

<audio
  bind:this={playbackAudio}
  preload="metadata"
  class="sr-only"
  onended={() => (playingKey = '')}
  onerror={() => {
    if (playingKey)
      error = 'Playback failed: the audio file could not be decoded or loaded.';
    playingKey = '';
  }}
></audio>

<div class="voice-manager mx-auto flex w-full min-w-0 max-w-7xl flex-col">
  {#if !embedded}<button
      onclick={onback}
      class="muted mb-6 flex shrink-0 items-center gap-2 self-start text-sm font-semibold"
      ><ArrowLeft size={17} /> Workspace</button
    >
    <header
      class="mb-5 flex shrink-0 flex-wrap items-end justify-between gap-4"
    >
      <div>
        <h1 class="mt-2 text-4xl font-semibold">Voice Library</h1>
        <p class="muted mt-2 text-sm">
          Design, record, and manage cloning references, or compare provider
          voices in one workspace.
        </p>
      </div>
      {#if activeView === 'references'}<div class="flex gap-2">
          <button onclick={() => openVoiceDesigner()} class="btn btn-primary"
            ><WandSparkles size={16} /> Design voice</button
          >
          <button
            onclick={() => (tourOpen = true)}
            class="rounded-xl border border-[var(--line)] px-4 py-2 text-sm font-semibold"
            >Tour</button
          >
        </div>{/if}
    </header>
  {/if}
  {#if !detailOnly && !referencesOnly}<div
      class="mb-6 flex shrink-0 flex-wrap gap-2 border-b border-[var(--line)]"
    >
      <button
        onclick={() => (activeView = 'references')}
        class:active={activeView === 'references'}
        class="library-tab"><Library size={16} /> Reference samples</button
      ><button
        onclick={() => (activeView = 'prebuilt')}
        class:active={activeView === 'prebuilt'}
        class="library-tab"><AudioLines size={16} /> Pre-built voices</button
      >
      {#if embedded && activeView === 'references'}<button
          onclick={() => openVoiceDesigner()}
          class="btn btn-sm btn-primary mb-2 ml-auto self-center"
          ><WandSparkles size={15} /> Design voice</button
        >{/if}
    </div>{/if}
  {#if activeView === 'references'}
    {#if error}<div
        role="alert"
        class="mb-4 flex items-start gap-2 rounded-xl border border-red-400/40 bg-red-500/10 px-4 py-3 text-sm"
      >
        <CircleAlert class="mt-0.5 shrink-0" size={16} /><span>{error}</span>
      </div>{/if}
    {#if notice}<div
        role="status"
        class="mb-4 rounded-xl border border-[var(--line)] bg-[var(--accent-soft)] px-4 py-3 text-sm"
      >
        {notice}
      </div>{/if}

    {#if !explicitService && cloningProviders.length}
      <div class="mb-5 flex justify-end">
        <label
          class="flex w-full min-w-0 flex-col gap-2 text-xs font-semibold sm:w-auto sm:flex-row sm:items-center"
          >Voice cloning provider<select
            bind:value={selectedProviderService}
            disabled={publishing}
            class="min-w-0 max-w-full rounded-xl border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-sm font-normal disabled:opacity-40"
            ><option value="">Choose a provider</option
            >{#each cloningProviders as service}<option value={service.id}
                >{service.name}{service.available === false
                  ? ' · unavailable'
                  : ''}</option
              >{/each}</select
          ></label
        >
      </div>
    {/if}

    <div
      class={`grid min-w-0 grid-cols-1 items-start gap-5 ${detailOnly || focused ? '' : 'lg:grid-cols-[minmax(0,20rem)_minmax(0,1fr)]'}`}
    >
      {#if focused && selected}<div class="flex flex-wrap items-center gap-3">
          <button
            class="btn btn-sm"
            disabled={starting ||
              recording ||
              stopping ||
              uploadingSample ||
              savingRecording ||
              publishing}
            onclick={() => (pickerOpen = !pickerOpen)}
            >{pickerOpen
              ? 'Hide voice selector'
              : 'Choose another voice'}</button
          >
        </div>{/if}
      {#if !detailOnly && (!focused || pickerOpen)}<aside
          class="surface flex min-w-0 flex-col rounded-3xl p-4"
        >
          {#if focused}<h3 class="mb-3 text-sm font-semibold">
              Create a reference voice
            </h3>{/if}
          <form
            class="relative flex gap-2"
            onsubmit={(event) => {
              event.preventDefault();
              void createVoice();
            }}
          >
            <input
              bind:this={newNameInput}
              bind:value={newName}
              oninput={() => (nameRequired = false)}
              aria-label="New voice name"
              aria-invalid={nameRequired}
              aria-describedby={nameRequired
                ? 'voice-name-required'
                : undefined}
              placeholder="New voice"
              class:border-red-500={nameRequired}
              class="min-w-0 flex-1 rounded-xl border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-sm"
            /><button
              type="submit"
              disabled={creatingVoice || !canEdit || !workspaceId}
              aria-label="Add voice"
              title="Add voice"
              class="btn btn-icon btn-primary"><Plus size={17} /></button
            >{#if nameRequired}<div
                id="voice-name-required"
                role="tooltip"
                class="absolute left-1 top-[calc(100%+.45rem)] z-10 rounded-lg bg-[var(--ink)] px-3 py-2 text-xs font-semibold text-[var(--paper-strong)] shadow-lg"
              >
                Enter a voice name first.<span
                  class="absolute -top-1 left-4 size-2 rotate-45 bg-[var(--ink)]"
                ></span>
              </div>{/if}
          </form>
          <details class="mt-4" open={!focused}>
            <summary class="cursor-pointer text-sm font-semibold"
              >Add a sample to an existing voice</summary
            >
            <label class="mt-3 block"
              ><span class="sr-only">Find a reference voice</span><input
                class="input w-full"
                type="search"
                placeholder="Search saved voices…"
                bind:value={referenceSearch}
              /></label
            >
            <div class="mt-3 max-h-72 space-y-1 overflow-y-auto">
              {#each referenceVoices as voice}<button
                  onclick={() => {
                    if (selected?.id === voice.id)
                      void choose(voice).catch(report);
                    else leaveVoice(() => void choose(voice).catch(report));
                  }}
                  class:active={selected?.id === voice.id}
                  class="flex w-full items-center gap-3 rounded-xl px-3 py-3 text-left"
                  ><Library size={17} /><span
                    class="min-w-0 flex-1 truncate font-semibold"
                    >{voice.name}</span
                  ><span class="muted text-xs"
                    >{voice.language
                      ? voiceLanguageName(voice.language)
                      : ''}</span
                  ></button
                >{:else}<p class="muted p-5 text-center text-sm">
                  Create a voice to add samples.
                </p>{/each}
            </div>
          </details>
        </aside>{/if}

      <section
        class="surface min-w-0 rounded-3xl p-5 [overflow-wrap:anywhere] sm:p-7"
      >
        {#if selected}
          <div class="mb-6 flex flex-wrap items-center justify-between gap-4">
            {#if !profileManaged}<div>
                <div class="flex flex-wrap items-center gap-2">
                  <h2 class="text-2xl font-semibold">{selected.name}</h2>
                  {#if selected.bundled}<span
                      class="rounded-full bg-[var(--accent-soft)] px-2 py-1 text-[0.65rem] font-bold uppercase tracking-wide text-[var(--accent)]"
                      >Bundled</span
                    >{/if}
                </div>
                <p class="muted text-sm">
                  Review playback, transcripts, and recordings in one place.
                </p>
              </div>{/if}
            <div class="flex flex-wrap items-center justify-end gap-2">
              {#if !selected.bundled}{#if !profileManaged}<button
                    onclick={() => (editingVoice = !editingVoice)}
                    class="stt-control font-semibold"
                    disabled={!canEdit}><Pencil size={15} /> Edit voice</button
                  >{/if}<button
                  onclick={requestDeleteVoice}
                  disabled={deletingVoice || !canEdit}
                  class="stt-control font-semibold text-[var(--danger)] disabled:opacity-40"
                  ><Trash2 size={15} />
                  {deletingVoice ? 'Deleting…' : 'Delete voice'}</button
                >{/if}
            </div>
          </div>

          {#if designWarning}<p
              role="note"
              class="mb-5 rounded-2xl border border-[var(--line)] bg-[var(--accent-soft)] p-4 text-sm"
            >
              {designWarning}
            </p>{/if}

          {#if editingVoice && !selected.bundled}<section
              class="mb-5 grid gap-3 rounded-2xl border border-[var(--line)] p-4 sm:grid-cols-2"
            >
              <label class="text-xs font-semibold"
                >Name<input
                  bind:value={editName}
                  class="mt-1 w-full rounded-xl border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-sm font-normal"
                /></label
              ><label class="text-xs font-semibold"
                >Language<input
                  bind:value={editLanguage}
                  placeholder="en"
                  class="mt-1 w-full rounded-xl border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-sm font-normal"
                /></label
              ><label class="text-xs font-semibold sm:col-span-2"
                >Voice category
                <select
                  class="mt-1 w-full rounded-xl border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-sm font-normal"
                  bind:value={editCategory}
                >
                  {#each voiceCategories as category}<option value={category}
                      >{category}</option
                    >{/each}
                </select>
              </label><label class="text-xs font-semibold sm:col-span-2"
                >Description<textarea
                  bind:value={editDescription}
                  rows="2"
                  class="mt-1 w-full rounded-xl border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-sm font-normal"
                ></textarea></label
              >
              <div class="flex justify-end gap-2 sm:col-span-2">
                <button onclick={() => (editingVoice = false)} class="btn"
                  >Cancel</button
                ><button
                  onclick={saveVoice}
                  disabled={savingVoice || !editName.trim() || !canEdit}
                  class="btn btn-primary disabled:opacity-40"
                  ><Save size={15} />
                  {savingVoice ? 'Saving…' : 'Save voice'}</button
                >
              </div>
            </section>{/if}

          <section
            class="mb-5 flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-[var(--line)] p-4"
            aria-busy={uploadingSample}
          >
            <div>
              <h3 class="font-semibold">Samples</h3>
              <p class="muted mt-1 text-xs">
                {selected.available_sample_count ??
                  samples.filter((sample) => sample.available !== false).length}
                readable sample{(selected.available_sample_count ??
                  samples.length) === 1
                  ? ''
                  : 's'} · add clean speech references for reusable voices.
              </p>
            </div>
            {#if !selected.bundled}<div class="flex flex-wrap gap-2">
                <button
                  type="button"
                  onclick={() => openVoiceDesigner(selected?.id)}
                  disabled={!canEdit || !workspaceId}
                  class="btn btn-secondary"
                  ><WandSparkles size={16} /> Design sample</button
                ><button
                  type="button"
                  onclick={() => sampleUploadInput?.click()}
                  disabled={!canEdit || !workspaceId || uploadingSample}
                  class="btn btn-primary disabled:opacity-40"
                  ><CloudUpload size={16} />
                  {uploadingSample ? 'Uploading…' : 'Upload sample'}</button
                >
                <button
                  type="button"
                  onclick={() => (referenceImportOpen = true)}
                  disabled={!canEdit || !workspaceId || uploadingSample}
                  class="btn btn-secondary">Trim & import…</button
                >
              </div>
              <input
                bind:this={sampleUploadInput}
                type="file"
                accept="audio/*"
                disabled={!canEdit || !workspaceId || uploadingSample}
                onchange={uploadReference}
                class="sr-only"
              />{/if}
          </section>

          <div class="mb-4 flex flex-wrap items-end justify-between gap-3">
            <label
              class="w-full min-w-0 max-w-full text-sm font-semibold sm:w-auto"
              >Voice language
              {#key selected.id}
                <select
                  value={sampleLanguage}
                  onchange={(event) =>
                    void changeVoiceLanguage(event.currentTarget)}
                  disabled={selected.bundled ||
                    !canEdit ||
                    savingVoice ||
                    transcribingCount > 0 ||
                    recording ||
                    savingRecording}
                  class="mt-1 block w-full min-w-0 max-w-full rounded-xl border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-sm font-normal sm:w-52"
                >
                  {#if !LANGUAGE_OPTIONS.some((item) => item.value === sampleLanguage)}<option
                      value={sampleLanguage}>{sampleLanguage}</option
                    >{/if}
                  {#each LANGUAGE_OPTIONS as item}<option value={item.value}
                      >{item.label}</option
                    >{/each}
                </select>
              {/key}
            </label>
            <button
              onclick={transcribeMissing}
              disabled={!canEdit ||
                !workspaceId ||
                !canTranscribe ||
                transcribingMissing ||
                transcribingCount > 0 ||
                Boolean(sampleLanguageProblem) ||
                !samples.some((item) => !item.transcript_reviewed)}
              class="btn btn-secondary"
              ><WandSparkles size={16} />{transcribingMissing
                ? 'Transcribing…'
                : 'Transcribe missing'}</button
            >
          </div>
          <details class="mb-5 rounded-2xl border border-[var(--line)] p-4">
            <summary class="cursor-pointer text-sm font-semibold"
              >Transcription settings <span class="muted font-normal"
                >· {sttEngineName()}{enginePreference === 'auto'
                  ? ' · automatic'
                  : ''}</span
              ></summary
            >
            <p class="muted mb-3 mt-2 text-xs">
              Automatic uses Parakeet for supported languages and Whisper
              otherwise. Each transcript remains editable before you save it.
            </p>
            {#if sampleLanguageProblem}<p
                class="mb-3 text-sm text-[var(--danger)]"
                role="alert"
              >
                {sampleLanguageProblem}
              </p>{/if}
            <div class="mb-5 flex flex-wrap items-center justify-end gap-3">
              <div class="stt-toolbar">
                <select
                  bind:value={enginePreference}
                  disabled={!canTranscribe || transcribingCount > 0}
                  aria-label="Transcription model"
                  ><option value="auto"
                    >Automatic · {automaticEngine === 'parakeet'
                      ? 'Parakeet'
                      : 'Whisper'}</option
                  ><option
                    value="whisper"
                    disabled={Boolean(
                      sttLanguageProblem(
                        capabilities,
                        'whisper',
                        sampleLanguage
                      )
                    )}>{sttModelLabel('whisper', 'Whisper large-v3')}</option
                  ><option
                    value="parakeet"
                    disabled={Boolean(
                      sttLanguageProblem(
                        capabilities,
                        'parakeet',
                        sampleLanguage
                      )
                    )}>{sttModelLabel('parakeet', 'Parakeet 0.6B v3')}</option
                  ><option
                    value="moss"
                    disabled={Boolean(
                      sttLanguageProblem(capabilities, 'moss', sampleLanguage)
                    )}>{sttModelLabel('moss', 'MOSS Diarize 0.9B')}</option
                  ></select
                ><select
                  bind:value={modelQuantization}
                  disabled={!canTranscribe || transcribingCount > 0}
                  aria-label="Transcription model precision"
                  ><option value="f16">FP16</option
                  >{#if engine === 'whisper'}<option value="q5_0">Q5_0</option
                    >{:else if engine === 'parakeet'}<option value="q8_0"
                      >Q8_0</option
                    ><option value="q5_0">Q5_0</option><option value="q4_k"
                      >Q4_K</option
                    >{:else}<option value="q8_0">Q8_0 · recommended</option
                    ><option value="q4_k">Q4_K</option>{/if}</select
                ><select
                  bind:value={computeBackend}
                  disabled={!canTranscribe || transcribingCount > 0}
                  aria-label="Transcription compute backend"
                  ><option value="auto">Automatic compute</option><option
                    value="cpu">CPU</option
                  ><option value="cuda">CUDA</option><option value="vulkan"
                    >Vulkan</option
                  ><option value="metal">Metal</option></select
                ><label class="stt-control"
                  ><input
                    bind:checked={vadEnabled}
                    disabled={transcribingCount > 0}
                    type="checkbox"
                    class="accent-[var(--accent)]"
                  /><span>VAD</span></label
                ><label
                  class:opacity-45={!vadEnabled}
                  class="stt-control vad-threshold"
                  ><span>VAD threshold</span><input
                    bind:value={vadThreshold}
                    aria-label="VAD threshold"
                    type="range"
                    min="0"
                    max="1"
                    step="0.05"
                    disabled={!vadEnabled || transcribingCount > 0}
                  /><output>{Number(vadThreshold).toFixed(2)}</output></label
                >
              </div>
            </div>

            <div class="mb-4 flex justify-end">
              <button
                onclick={() => (sttSettingsOpen = true)}
                class="flex items-center gap-2 rounded-xl border border-[var(--line)] px-3 py-2 text-xs font-semibold"
                ><Settings2 size={15} /> All speech recognition and VAD defaults</button
              >
            </div>
          </details>
          {#if providerTarget}
            <section
              class="mb-5 flex flex-wrap items-center gap-4 rounded-2xl border border-[var(--accent)]/35 bg-[var(--accent-soft)] p-4"
            >
              <div class="min-w-0 flex-1">
                <div class="flex items-center gap-2 font-semibold">
                  {#if providerRegistration?.status === 'ready'}<CheckCircle2
                      size={17}
                    />{:else if providerUsesLinkedReferences}<Link2
                      size={17}
                    />{:else}<CloudUpload size={17} />{/if} Use with {providerTarget.name}
                </div>
                {#if providerUsesLinkedReferences && tooLong}{@render cropAdvice()}{:else}<p
                    class="muted mt-1 text-xs"
                  >
                    {#if providerRegistration?.status === 'ready' && providerUsesLinkedReferences}Linked
                      to the newest readable local sample. Replacing the sample
                      automatically updates what audio.cpp uses; the audio is
                      encoded only when synthesis starts.{:else if providerRegistration?.status === 'ready'}Uploaded
                      as “{providerRegistration.voice_id}”. The provider copy
                      matches the current reference.{:else if providerRegistration?.status === 'stale'}Uploaded
                      as “{providerRegistration.voice_id}”, but the local
                      reference changed. Upload again to refresh it.{:else if providerNeedsReviewedTranscript}This
                      provider needs an accurate reviewed transcript for the
                      newest sample. Transcribe or enter it below, then save the
                      review.{:else if providerUsesLinkedReferences && samples.some((sample) => sample.available !== false)}Links
                      this voice to its newest normalized local sample. Save a
                      reviewed transcript too: some models, such as Breeze,
                      F5-TTS and OmniVoice, refuse a voice without one, and it
                      helps others match the voice.{:else if samples.some((sample) => sample.available !== false)}Uploads
                      the newest normalized sample and stores the exact provider
                      voice ID returned by the API.{:else}Add, replace, or
                      record a readable sample first; local library names are
                      not sent to synthesis until the provider accepts them.{/if}
                  </p>{/if}
                {#if providerTarget.available === false}<p
                    class="mt-1 text-xs text-[var(--warning)]"
                  >
                    {providerUsesLinkedReferences
                      ? 'You can create the local link now; start audio.cpp before synthesis.'
                      : providerTarget.availability_reason ||
                        'Start this service before uploading.'}
                  </p>{/if}
              </div>
              <button
                onclick={publishVoice}
                disabled={!canEdit ||
                  !workspaceId ||
                  !samples.some((sample) => sample.available !== false) ||
                  publishing ||
                  providerNeedsReviewedTranscript ||
                  (providerUsesLinkedReferences && Boolean(tooLong)) ||
                  (providerTarget.available === false &&
                    !providerUsesLinkedReferences)}
                class="btn btn-primary disabled:opacity-40"
                >{#if publishing}<LoaderCircle
                    class="animate-spin"
                    size={16}
                  />{:else if providerUsesLinkedReferences}<Link2
                    size={16}
                  />{:else}<CloudUpload size={16} />{/if}
                {publishing
                  ? providerUsesLinkedReferences
                    ? 'Linking…'
                    : 'Uploading…'
                  : providerRegistration?.status === 'ready'
                    ? providerUsesLinkedReferences
                      ? 'Refresh link'
                      : 'Update provider voice'
                    : providerUsesLinkedReferences
                      ? `Link to ${providerTarget.name}`
                      : `Upload to ${providerTarget.name}`}</button
              >
            </section>
          {/if}
          {#if providerRegistrations.length}
            <section class="mb-5 rounded-2xl border border-[var(--line)] p-4">
              <h3 class="font-semibold">Provider links and copies</h3>
              <p class="muted mt-1 text-xs">
                Links keep using your newest local sample; copies live in the
                provider. Removing either does not delete the local voice or
                previously generated audio.
              </p>
              <div class="mt-3 space-y-2">
                {#each providerRegistrations as item}
                  <div
                    class="flex flex-wrap items-center gap-3 rounded-xl bg-[var(--paper)] px-3 py-3"
                  >
                    <div class="min-w-0 flex-1">
                      <div
                        class="flex flex-wrap items-center gap-2 text-sm font-semibold"
                      >
                        <span>{item.service?.name ?? item.serviceId}</span>
                        <span
                          class="rounded-full bg-[var(--accent-soft)] px-2 py-0.5 text-[0.65rem] uppercase tracking-wide"
                          >{item.registration.status ?? 'registered'}</span
                        >
                      </div>
                      <p
                        class="muted mt-1 truncate text-xs"
                        title={item.registration.voice_id}
                      >
                        {isLinkedRegistration(item.registration, item.service)
                          ? `Local reference link: ${item.registration.voice_id ?? 'unknown'}`
                          : `Provider ID: ${item.registration.voice_id ?? 'unknown'}`}
                      </p>
                    </div>
                    {#if item.registration.managed_by === 'pandrator' && (item.service?.supports_voice_deletion || isLinkedRegistration(item.registration, item.service))}
                      <button
                        type="button"
                        onclick={() => removeProvider(item.serviceId)}
                        disabled={!canEdit ||
                          !workspaceId ||
                          Boolean(removingProviders[item.serviceId])}
                        class="flex items-center gap-2 rounded-xl border border-red-400/50 px-3 py-2 text-xs font-semibold text-[var(--danger)] disabled:opacity-40"
                      >
                        {#if removingProviders[item.serviceId]}<LoaderCircle
                            size={14}
                            class="animate-spin"
                          />{:else if isLinkedRegistration(item.registration, item.service)}<Unlink
                            size={14}
                          />{:else}<Trash2 size={14} />{/if}
                        {removingProviders[item.serviceId]
                          ? 'Removing…'
                          : isLinkedRegistration(
                                item.registration,
                                item.service
                              )
                            ? 'Unlink'
                            : 'Remove from provider'}
                      </button>
                    {:else}
                      <span class="muted max-w-52 text-right text-xs">
                        {item.registration.managed_by !== 'pandrator'
                          ? 'Legacy copy—remove it in the provider.'
                          : 'This provider cannot remove voices remotely.'}
                      </span>
                    {/if}
                  </div>
                {/each}
              </div>
            </section>
          {/if}
          <section class="mb-7 rounded-2xl border border-[var(--line)] p-4">
            <div class="mb-3">
              <h3 class="font-semibold">Record a reference</h3>
              <p class="muted mt-1 text-xs">
                Permission is requested only when you enable the microphone. The
                recording remains local until you save it.
              </p>
            </div>
            <div class="flex flex-wrap items-center gap-3">
              {#if !microphoneReady}<button
                  onclick={() => refreshMicrophones(true)}
                  disabled={selected.bundled ||
                    microphoneBlocked ||
                    !canRecord ||
                    checkingMicrophone}
                  class="flex items-center gap-2 rounded-xl border border-[var(--line)] px-4 py-2 text-sm font-semibold disabled:opacity-40"
                  ><Mic size={16} />
                  {checkingMicrophone
                    ? 'Checking…'
                    : 'Enable microphone'}</button
                >{/if}
              <select
                bind:value={deviceId}
                aria-label="Microphone"
                disabled={!microphoneReady ||
                  !devices.length ||
                  starting ||
                  recording ||
                  stopping}
                class="min-w-48 rounded-xl border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-sm"
                ><option value="">Default microphone</option
                >{#each devices as device}<option value={device.deviceId}
                    >{device.label ||
                      `Microphone ${devices.indexOf(device) + 1}`}</option
                  >{/each}</select
              >
              {#if !recording && !stopping}<button
                  onclick={startRecording}
                  disabled={selected.bundled ||
                    !microphoneReady ||
                    !devices.length ||
                    starting ||
                    !canRecord}
                  class="flex items-center gap-2 rounded-xl bg-red-600 px-4 py-2 font-semibold text-white disabled:opacity-40"
                  ><Mic size={16} />
                  {starting ? 'Connecting…' : 'Record'}</button
                >{:else}<button
                  onclick={stopRecording}
                  disabled={stopping}
                  class="flex items-center gap-2 rounded-xl bg-red-600 px-4 py-2 font-semibold text-white disabled:opacity-60"
                  ><Square size={15} />
                  {stopping ? 'Finishing…' : `Stop · ${seconds}s`}</button
                >{/if}
              {#if recordingUrl}
                <button
                  aria-label={playingKey === 'recording'
                    ? 'Stop recording playback'
                    : 'Play recording'}
                  onclick={() => togglePlayback('recording', recordingUrl)}
                  class="flex items-center gap-2 rounded-xl border border-[var(--line)] px-3 py-2 text-sm font-semibold"
                  >{#if playingKey === 'recording'}<Square size={15} /> Stop{:else}<Play
                      size={16}
                    /> Preview{/if}</button
                >
                <button
                  onclick={discard}
                  aria-label="Discard recording"
                  class="rounded-xl border border-[var(--line)] p-2"
                  ><Trash2 size={16} /></button
                >
                <button
                  onclick={saveRecording}
                  disabled={!canEdit ||
                    !workspaceId ||
                    selected.bundled ||
                    savingRecording}
                  class="flex items-center gap-2 rounded-xl bg-[var(--accent)] px-4 py-2 font-semibold text-white disabled:opacity-50"
                  ><Save size={16} />
                  {savingRecording
                    ? cleanupNoise
                      ? 'Cleaning…'
                      : 'Normalizing…'
                    : 'Save sample'}</button
                >
                {#if savingRecording}<button
                    onclick={cancelSavingRecording}
                    disabled={cancelingRecording}
                    class="flex items-center gap-2 rounded-xl border border-[var(--line)] px-3 py-2 text-sm font-semibold disabled:opacity-50"
                    >{cancelingRecording ? 'Canceling…' : 'Cancel save'}</button
                  >{/if}
              {/if}
            </div>
            {#if recordingUrl}<div class="mt-3 max-w-xl">
                <label
                  class="flex cursor-pointer items-start gap-2 rounded-xl border border-[var(--line)] px-3 py-2 text-xs font-semibold"
                  ><input
                    type="checkbox"
                    bind:checked={cleanupNoise}
                    disabled={savingRecording}
                    class="mt-0.5 accent-[var(--accent)]"
                  /><span
                    >Clean background noise with DeepFilterNet2<span
                      class="muted mt-0.5 block font-normal"
                      >Optional and off by default. The model downloads once on
                      first use and stays on this machine. Cleanup runs as a
                      server job, not live in the browser: preview the raw
                      recording above, then compare it with the saved sample
                      below.</span
                    ></span
                  ></label
                >
              </div>{/if}
            {#if microphoneBlocked}<p
                class="mt-2 text-xs text-[var(--warning)]"
              >
                Recording needs HTTPS or localhost. Over plain HTTP the browser
                keeps the microphone closed. You can upload a sample instead.
              </p>{/if}
            {#if !capabilities?.ffmpeg?.available}<p
                class="mt-2 text-xs text-[var(--warning)]"
              >
                Recording is disabled until FFmpeg is available.
              </p>{/if}
          </section>

          <div class="space-y-4">
            {#each samples as sample, sampleIndex (sample.id)}
              <article class="rounded-2xl border border-[var(--line)] p-4">
                <div class="mb-3 flex flex-wrap items-center gap-2">
                  <h4 class="font-semibold">Sample {sampleIndex + 1}</h4>
                  <span
                    class="rounded-full bg-[var(--accent-soft)] px-2 py-0.5 text-[0.65rem] font-semibold uppercase tracking-wide"
                    >{sample.available === false
                      ? 'Missing audio'
                      : 'Ready'}</span
                  >
                  {#if selected.preferred_sample_id === sample.id}<span
                      class="muted text-xs"
                      >Used for the next provider upload</span
                    >{/if}
                </div>
                {#if selected.preferred_sample_id === sample.id && tooLong}{@render cropAdvice()}{/if}
                <div class="flex flex-wrap items-center gap-3">
                  <button
                    aria-label={playingKey === sample.id
                      ? 'Stop sample playback'
                      : sample.available === false
                        ? 'Sample file missing'
                        : 'Play sample'}
                    disabled={sample.available === false}
                    onclick={() =>
                      togglePlayback(
                        sample.id,
                        `/api/v1/artifacts/${sample.artifact_id}/content`
                      )}
                    class="flex items-center gap-2 rounded-xl border border-[var(--line)] px-3 py-2 text-sm font-semibold disabled:opacity-40"
                    >{#if playingKey === sample.id}<Square size={15} /> Stop{:else}<Volume2
                        size={16}
                      /> Play sample{/if}</button
                  >
                  <button
                    onclick={() => transcribe(sample)}
                    disabled={!canEdit ||
                      !workspaceId ||
                      !canTranscribe ||
                      sample.available === false ||
                      Boolean(transcribing[sample.id]) ||
                      transcribingMissing}
                    aria-busy={Boolean(transcribing[sample.id])}
                    class="flex items-center gap-2 rounded-xl border border-[var(--line)] px-3 py-2 text-sm font-semibold disabled:opacity-40"
                    >{#if transcribing[sample.id]}<LoaderCircle
                        class="animate-spin"
                        size={15}
                      />{:else}<WandSparkles size={15} />{/if}
                    {transcribing[sample.id]
                      ? 'Transcribing…'
                      : 'Transcribe'}</button
                  >
                  <span class="muted text-xs" aria-live="polite"
                    >{sample.available === false
                      ? 'Audio file missing · replace or remove this entry'
                      : transcribing[sample.id]
                        ? 'Speech recognition is running'
                        : sample.transcript_reviewed
                          ? 'Transcript reviewed'
                          : 'Transcript not reviewed'}</span
                  >
                  {#if !selected.bundled}<span
                      class="ml-auto flex items-center gap-2"
                      ><label
                        class:pointer-events-none={!canEdit ||
                          !workspaceId ||
                          Boolean(replacingSamples[sample.id])}
                        class="cursor-pointer rounded-xl border border-[var(--line)] px-3 py-2 text-xs font-semibold"
                        >{replacingSamples[sample.id]
                          ? 'Replacing…'
                          : 'Replace audio'}<input
                          type="file"
                          accept="audio/*"
                          onchange={(event) => replaceReference(sample, event)}
                          disabled={!canEdit ||
                            !workspaceId ||
                            Boolean(replacingSamples[sample.id])}
                          class="sr-only"
                        /></label
                      ><button
                        onclick={() => deleteSample(sample)}
                        disabled={Boolean(deletingSamples[sample.id]) ||
                          !canEdit}
                        aria-label="Delete voice sample"
                        class="flex items-center gap-1.5 rounded-xl border border-[var(--line)] px-3 py-2 text-xs font-semibold text-[var(--danger)] disabled:opacity-40"
                        ><Trash2 size={15} />
                        {deletingSamples[sample.id]
                          ? 'Removing…'
                          : 'Remove'}</button
                      ></span
                    >{/if}
                </div>
                <details
                  class="mt-3 rounded-xl border border-[var(--line)] px-3 py-2"
                >
                  <summary class="cursor-pointer text-sm font-semibold">
                    Transcript and recognition · {sample.transcript_reviewed
                      ? 'reviewed'
                      : 'needs review'}
                  </summary>
                  <textarea
                    bind:value={transcripts[sample.id]}
                    disabled={selected.bundled}
                    rows="3"
                    placeholder="Transcript will remain unsaved until you review it."
                    class="mt-3 w-full rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3 text-sm"
                  ></textarea>
                  <div class="mt-2 flex justify-end">
                    <button
                      onclick={() => saveTranscript(sample)}
                      disabled={!canEdit ||
                        !workspaceId ||
                        selected.bundled ||
                        !transcripts[sample.id]?.trim()}
                      class="flex items-center gap-2 rounded-lg bg-[var(--accent)] px-3 py-2 text-xs font-semibold text-white disabled:opacity-40"
                      ><Save size={14} /> Save reviewed transcript</button
                    >
                  </div>
                </details>
              </article>
            {:else}
              <div
                class="muted rounded-2xl border border-dashed border-[var(--line)] p-10 text-center"
              >
                <Play class="mx-auto mb-2" size={22} /> Add the first clean voice
                sample by recording, designing, or uploading one.
                {#if !selected.bundled}<div
                    class="mx-auto mt-4 flex w-fit flex-wrap justify-center gap-2"
                  >
                    <button
                      type="button"
                      onclick={() => openVoiceDesigner(selected?.id)}
                      class="btn btn-secondary"
                      ><WandSparkles size={16} /> Design sample</button
                    ><button
                      type="button"
                      onclick={() => sampleUploadInput?.click()}
                      disabled={!canEdit || !workspaceId || uploadingSample}
                      class="btn btn-primary disabled:opacity-40"
                      ><CloudUpload size={16} />
                      {uploadingSample ? 'Uploading…' : 'Upload sample'}</button
                    >
                  </div>{/if}
              </div>
            {/each}
          </div>
        {:else}
          <div class="grid h-full min-h-96 place-items-center text-center">
            <div>
              <Library class="mx-auto text-[var(--accent)]" size={30} />
              <h2 class="mt-3 text-xl font-semibold">Select a voice</h2>
              <p class="muted mt-1">
                Create a voice or select one from the list.
              </p>
            </div>
          </div>
        {/if}
      </section>
    </div>
  {:else}
    <div>
      {#if workspaceId}{#key workspaceId}<PrebuiltVoiceLibrary
            initialService={requestedService}
            {workspaceId}
            {canEdit}
          />{/key}{/if}
    </div>
  {/if}
</div>
{#if voiceDesignOpen && canEdit && workspaceId}{#key workspaceId}<VoiceDesignDialog
      services={ttsServices}
      {voices}
      {workspaceId}
      {canEdit}
      initialVoiceId={designInitialVoiceId}
      onclose={() => (voiceDesignOpen = false)}
      onsaved={designedVoiceSaved}
    />{/key}{/if}
{#if referenceImportOpen && selected && !selected.bundled && canEdit && workspaceId}
  {#key `${workspaceId}:${selected.id}`}
    <ReferenceAudioImport
      {workspaceId}
      {canEdit}
      voiceId={selected.id}
      revision={selected.revision}
      language={sampleLanguage}
      {samples}
      preferredSampleId={selected.preferred_sample_id}
      maxSeconds={tooLong ? Math.floor(tooLong.limit) : undefined}
      onclose={() => (referenceImportOpen = false)}
      onchanged={async () => {
        await loadVoices();
        if (selected) await choose(selected);
        notice =
          'New sample saved. Review or transcribe its excerpt before using it.';
      }}
    />
  {/key}
{/if}
{#if deleteDialogOpen && selected}<div
    class="fixed inset-0 z-[80] grid place-items-center bg-black/45 p-4 backdrop-blur-sm"
    role="presentation"
  >
    <div
      use:modalFocus={{
        // While it is being deleted, a failure needs a place to be said.
        onclose: () => {
          if (!deletingVoice) deleteDialogOpen = false;
        }
      }}
      class="surface max-h-[94vh] w-full max-w-xl overflow-y-auto rounded-3xl p-6 shadow-2xl"
      role="dialog"
      aria-modal="true"
      aria-labelledby="delete-voice-title"
    >
      <h2 id="delete-voice-title" class="text-xl font-semibold">
        Delete “{selected.name}”?
      </h2>
      <p class="muted mt-2 text-sm leading-relaxed">
        The local voice and {samples.length} sample{samples.length === 1
          ? ''
          : 's'} will be deleted. Existing generated audio is not affected.
      </p>
      {#if providerRegistrations.length}
        <fieldset class="mt-5 space-y-2">
          <legend class="mb-2 text-sm font-semibold">
            Also remove provider links and managed copies (optional)
          </legend>
          {#each providerRegistrations as item}
            {@const removable =
              item.registration.managed_by === 'pandrator' &&
              (item.service?.supports_voice_deletion === true ||
                isLinkedRegistration(item.registration, item.service))}
            <label
              class="flex items-start gap-3 rounded-xl border border-[var(--line)] p-3"
              class:opacity-60={!removable}
            >
              <input
                type="checkbox"
                bind:checked={deleteProviderSelection[item.serviceId]}
                disabled={!removable || deletingVoice}
                class="mt-1"
              />
              <span class="min-w-0">
                <span class="block text-sm font-semibold"
                  >{item.service?.name ?? item.serviceId}</span
                >
                <span class="muted mt-0.5 block text-xs">
                  {removable
                    ? isLinkedRegistration(item.registration, item.service)
                      ? 'Remove the local audio.cpp link before deleting this voice.'
                      : 'Remove the Pandrator-managed copy before deleting locally.'
                    : item.registration.managed_by !== 'pandrator'
                      ? 'Legacy registration: ownership cannot be verified, so remote deletion is disabled.'
                      : 'This provider does not support remote voice deletion.'}
                </span>
              </span>
            </label>
          {/each}
        </fieldset>
      {/if}
      <p class="muted mt-4 text-xs">
        If selected link or provider cleanup fails, the local voice will be
        retained so you can retry without losing its samples.
      </p>
      <DialogError message={deleteError} />
      <div class="mt-6 flex justify-end gap-2">
        <button
          type="button"
          onclick={() => (deleteDialogOpen = false)}
          disabled={deletingVoice}
          class="rounded-xl border border-[var(--line)] px-4 py-2 text-sm font-semibold disabled:opacity-40"
          >Cancel</button
        >
        <button
          type="button"
          onclick={deleteVoice}
          disabled={deletingVoice || !canEdit}
          class="flex items-center gap-2 rounded-xl bg-red-600 px-4 py-2 text-sm font-semibold text-white disabled:opacity-40"
          >{#if deletingVoice}<LoaderCircle
              size={16}
              class="animate-spin"
            />{/if}
          {deletingVoice ? 'Deleting…' : 'Delete local voice'}</button
        >
      </div>
    </div>
  </div>{/if}
<GuidedTour tourId="voices" steps={tourSteps} bind:open={tourOpen} />
{#if sttSettingsOpen}<SettingsModal
    section="stt"
    title="Speech recognition and VAD defaults"
    description="These defaults are reused for voice-reference transcription and new project transcription runs. Per-operation controls can still override them."
    onclose={() => (sttSettingsOpen = false)}
  />{/if}

<style>
  aside button.active {
    background: var(--accent-soft);
    color: var(--accent);
  }
  .library-tab {
    display: inline-flex;
    align-items: center;
    gap: 0.45rem;
    border-bottom: 2px solid transparent;
    padding: 0.75rem 1rem;
    color: var(--muted);
    font-size: 0.82rem;
    font-weight: 700;
  }
  .library-tab.active {
    border-color: var(--accent);
    color: var(--ink);
  }
  .stt-toolbar {
    display: flex;
    flex-wrap: wrap;
    justify-content: flex-end;
    gap: 0.5rem;
  }
  .stt-toolbar select,
  .stt-control {
    display: inline-flex;
    min-height: 2.75rem;
    align-items: center;
    gap: 0.5rem;
    border: 1px solid var(--line);
    border-radius: 0.75rem;
    background: var(--paper);
    padding: 0.55rem 0.75rem;
    color: var(--ink);
    font-size: 0.8rem;
    line-height: 1.2;
  }
  .vad-threshold {
    display: grid;
    grid-template-columns: auto 6rem 2.25rem;
    align-items: center;
  }
  .vad-threshold input {
    width: 100%;
    accent-color: var(--accent);
  }
  .vad-threshold output {
    text-align: right;
    font-size: 0.72rem;
    font-variant-numeric: tabular-nums;
    font-weight: 700;
  }
</style>
