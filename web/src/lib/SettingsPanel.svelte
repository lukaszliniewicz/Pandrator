<script lang="ts">
  import ProviderModelLifecycleNotice from './ProviderModelLifecycleNotice.svelte';
  import { errorMessage } from './errors';
  import {
    ChevronDown,
    ExternalLink,
    Globe2,
    RotateCcw,
    Save,
    ShieldCheck,
    TriangleAlert
  } from '@lucide/svelte';
  import { sessionApi } from './domain-api';
  import { appState } from './app-state.svelte';
  import { getTtsServiceDetail } from './tts-catalogue-cache';
  import type { SettingsPayload, TtsService, VoiceRecord } from './api-models';
  import { onMount } from 'svelte';
  import { voiceApi } from './admin-api';
  import {
    needsReviewedTranscript,
    serviceMatches,
    unnamedSpeech
  } from './tts-provider-policy';
  import {
    defaultVoiceForLanguage,
    languagesForService,
    describeVoice,
    voiceSupportsLanguage
  } from './voice-catalog';
  import { LANGUAGE_OPTIONS } from './settings-fields';
  import AudioCppModelSettings from './AudioCppModelSettings.svelte';
  import {
    mergeModelTuningMaps,
    promoteToDefaults,
    modelTuningMap
  } from './audio-cpp-model-settings';
  import ElevenLabsModelSettings from './ElevenLabsModelSettings.svelte';
  import { elevenLabsVoiceSettingsError } from './elevenlabs-settings';
  import AudioCppModelDetails from './AudioCppModelDetails.svelte';
  import LocalModelPicker from './LocalModelPicker.svelte';
  import SettingField from './SettingField.svelte';
  import ChoiceDialog from './ChoiceDialog.svelte';
  import SubtitleLimitsSummary from './SubtitleLimitsSummary.svelte';
  import TtsServiceSelect from './TtsServiceSelect.svelte';
  import { settingApplies } from './settings-fields';
  import NarrationPlanSettings from './NarrationPlanSettings.svelte';
  import { notifySessionFlowChange } from './session-flow';

  let {
    sessionId,
    section,
    title,
    description = '',
    collapsible = false,
    initiallyOpen = false,
    initialOverride = {},
    onpersisted
  }: {
    sessionId: string;
    section: string;
    title: string;
    description?: string;
    collapsible?: boolean;
    initiallyOpen?: boolean;
    initialOverride?: Record<string, unknown>;
    onpersisted?: (payload: SettingsPayload) => void | Promise<void>;
  } = $props();
  let payload = $state<SettingsPayload | null>(null);
  let loadError = $state('');
  const canManageDefaults = $derived(
    appState.canManageWorkspace(payload?.workspace_id)
  );
  let override = $state<Record<string, unknown>>({});
  let advanced = $state(false);
  let saving = $state(false);
  let confirmReset = $state(false);
  let message = $state('');
  let audiobook = $state(false);
  let narrationSettings = $state<{
    persist: () => Promise<void>;
    validate: () => void;
  }>();
  const common: Record<string, string[]> = {
    text: [
      'enable_sentence_splitting',
      'max_sentence_length',
      'audiobook_sentence_packing',
      'audiobook_sentence_packing_threshold',
      'enable_sentence_appending',
      'audiobook_dialogue_flow',
      'enable_nemo_normalization',
      'normalize_all_caps',
      'llm_tts_document_optimization',
      'llm_tts_optimization',
      'apply_reviewed_pronunciations',
      'llm_tts_document_batch_size',
      'llm_tts_batch_size'
    ],
    stt: [
      'caption_alignment_method',
      'caption_alignment_ctc_model',
      'caption_alignment_padding_ms',
      'caption_alignment_batch_seconds',
      'caption_alignment_min_confidence',
      'caption_alignment_fallback_coverage',
      'stt_engine',
      'stt_model_quantization',
      'qwen_asr_model',
      'stt_compute_backend',
      'stt_compute_device',
      'stt_language',
      'stt_transcribe_style',
      'transcription_vocal_isolation',
      'whisper_prompt',
      'moss_max_chunk_seconds',
      'moss_chunk_overlap_seconds',
      'moss_vad_enabled',
      'moss_ctc_alignment_enabled',
      'moss_ctc_padding_seconds',
      'crispasr_vad_enabled',
      'crispasr_vad_threshold',
      'crispasr_vad_min_speech_ms',
      'crispasr_vad_min_silence_ms',
      'crispasr_vad_max_speech_seconds',
      'crispasr_vad_speech_pad_ms',
      'diarization_enabled'
    ],
    subtitles: [
      'language_defaults',
      'max_lines',
      'max_chars_per_line',
      'max_cps',
      'min_duration_ms',
      'max_duration_ms',
      'min_gap_ms',
      'phrase_gap_ms',
      'hard_gap_ms',
      'sentence_boundary_threshold',
      'boundary_correction_enabled'
    ],
    source_passages: [
      'min_chars',
      'preferred_chars',
      'sentence_lookahead_chars',
      'cue_join_gap_ms',
      'diagnostic_span_ms'
    ],
    correction: [
      'enabled',
      'model_name',
      'reasoning_effort',
      'correction_style',
      'llm_concurrent_calls',
      'timing_context_mode',
      'substantial_gap_ms',
      'instructions',
      'char_limit',
      'max_segments_per_batch',
      'no_remove_subtitles',
      'context_before',
      'context_after',
      'web_research_enabled',
      'web_research_provider',
      'web_research_model_name',
      'web_research_mode',
      'web_research_context_fraction',
      'web_research_language',
      'web_research_max_searches',
      'web_research_max_extractions',
      'web_research_preferred_domains',
      'web_research_blocked_domains',
      'request_timeout_seconds'
    ],
    translation: [
      'enabled',
      'backend',
      'source_language',
      'target_language',
      'model_name',
      'reasoning_effort',
      'llm_concurrent_calls',
      'timing_context_mode',
      'substantial_gap_ms',
      'instructions',
      'glossary',
      'glossary_enabled',
      'context',
      'context_before',
      'context_after',
      'char_limit',
      'max_segments_per_batch',
      'no_remove_subtitles',
      'web_research_enabled',
      'web_research_provider',
      'web_research_model_name',
      'web_research_mode',
      'web_research_context_fraction',
      'web_research_language',
      'web_research_max_searches',
      'web_research_max_extractions',
      'web_research_preferred_domains',
      'web_research_blocked_domains',
      'request_timeout_seconds'
    ],
    tts: [
      'service',
      'model',
      'voice',
      'language',
      'speed',
      'max_attempts',
      'retry_timeout_seconds',
      'tts_batch_size',
      'tts_concurrent_requests',
      'generation_prompt',
      'speech_block_min_chars',
      'speech_block_max_chars',
      'speech_block_merge_threshold',
      'speech_block_continuation_threshold_ms',
      'speech_block_max_internal_gap_ms'
    ],
    audio: [
      'audio_verification_mode',
      'sentence_silence_ms',
      'paragraph_silence_ms',
      'clause_silence_ms',
      'in_segment_voice_change_silence_ms',
      'voice_change_silence_ms',
      'chapter_silence_ms',
      'chapter_title_silence_ms',
      'trailing_breath_removal_enabled',
      'fade_enabled',
      'fade_in_ms',
      'fade_out_ms',
      'synchronization_delay_ms',
      'synchronization_speed',
      'synchronization_slowdown_enabled',
      'synchronization_trim_silence',
      'synchronization_sentence_gap_ms',
      'synchronization_min_block_gap_ms'
    ],
    rvc: [
      'enabled',
      'model',
      'pitch',
      'f0_method',
      'filter_radius',
      'index_rate',
      'volume_envelope',
      'protect'
    ],
    source_cleaning: [
      'agentic',
      'epub_table_mode',
      'epub_image_mode',
      'max_iterations',
      'pdf_ocr_mode',
      'pdf_ocr_language',
      'pdf_ocr_dpi',
      'pdf_remove_toc',
      'pdf_remove_repeated_marginals',
      'request_timeout_seconds'
    ],
    output: [
      'format',
      'bitrate',
      'export_mode',
      'audio_mode',
      'subtitle_mode',
      'subtitle_selection',
      'subtitle_format',
      'video_transcode',
      'burn_video_encoder',
      'burn_video_resolution',
      'burn_video_quality',
      'burn_video_speed',
      'burn_audio_codec',
      'burn_audio_bitrate',
      'title',
      'artist',
      'album',
      'genre',
      'language'
    ]
  };
  common.text.splice(
    7,
    0,
    'speech_optimization_mode',
    'speech_plan_save_proposals',
    'tts_optimization_model',
    'llm_concurrent_calls'
  );
  const value = (key: string, fallback: unknown) =>
    Object.prototype.hasOwnProperty.call(override, key)
      ? override[key]
      : fallback;
  const set = (key: string, next: unknown) =>
    (override = { ...override, [key]: next });
  let ttsServices = $state<TtsService[]>([]);
  // The voice and model controls appear only once the service catalogue loads.
  let ttsCatalogueLoading = $state(false);
  let localVoices = $state<VoiceRecord[]>([]);
  const effectiveTts: Record<string, unknown> = $derived({
    ...payload?.effective,
    ...override,
    audio_cpp_model_settings: mergeModelTuningMaps(
      payload?.global?.audio_cpp_model_settings,
      override.audio_cpp_model_settings
    )
  });
  const selectedTts = $derived(
    ttsServices.find((service) => serviceMatches(service, effectiveTts.service))
  );
  const audioCpp = $derived(
    selectedTts?.adapter === 'audio_cpp' ||
      ['audio_cpp', 'audio.cpp'].includes(
        String(effectiveTts.service).toLowerCase()
      )
  );
  // The model and voice that will speak where nobody chose a model.
  const unnamed = $derived(
    section === 'tts' && audioCpp && !effectiveTts.model
      ? unnamedSpeech(selectedTts, payload)
      : null
  );
  const selectedModel = $derived(
    String(effectiveTts.model || unnamed?.model || '')
  );
  const standardVoice = $derived(
    unnamed?.voice ||
      (audioCpp && selectedTts?.default_voices?.[selectedModel]
        ? defaultVoiceForLanguage(
            selectedTts,
            selectedModel,
            String(effectiveTts.language ?? '')
          )
        : '')
  );
  const modelDetailKey = $derived(
    section === 'tts' && audioCpp && selectedTts?.id && selectedModel
      ? JSON.stringify([selectedTts.id, selectedModel])
      : ''
  );
  let modelDetail = $state<TtsService | null>(null);
  let modelDetailLoading = $state(false);
  let modelDetailError = $state('');
  let modelDetailRetry = $state(0);
  let modelDetailRequest = 0;
  const modelMetadata = $derived(
    (modelDetail?.model_catalog ?? selectedTts?.model_catalog)?.find(
      (model) => model.id === selectedModel
    )
  );
  $effect(() => {
    // A primitive selection key prevents ordinary form edits from fetching
    // the catalogue again. Late responses never replace another model's
    // validation rules. Only this model's detailed metadata is requested.
    const key = modelDetailKey;
    const retry = modelDetailRetry;
    const request = ++modelDetailRequest;
    modelDetail = null;
    modelDetailError = '';
    modelDetailLoading = Boolean(key);
    if (!key) return;
    const [serviceId, model] = JSON.parse(key) as [string, string];
    void getTtsServiceDetail(serviceId, {
      sessionId,
      models: model,
      force: retry > 0
    })
      .then((detail) => {
        if (request === modelDetailRequest) modelDetail = detail.service;
      })
      .catch((caught) => {
        if (request === modelDetailRequest)
          modelDetailError = errorMessage(caught);
      })
      .finally(() => {
        if (request === modelDetailRequest) modelDetailLoading = false;
      });
    return () => {
      if (request === modelDetailRequest) modelDetailRequest += 1;
    };
  });
  const modelTuningError = $derived.by(() => {
    if (section === 'tts' && elevenV4)
      return elevenLabsVoiceSettingsError(selectedModel, elevenVoiceSettings);
    if (section !== 'tts' || !audioCpp) return '';
    const values = (
      effectiveTts.audio_cpp_model_settings as
        Record<string, Record<string, unknown>> | undefined
    )?.[selectedModel];
    if (!values || !Object.keys(values).length) return '';
    if (modelDetailLoading) return 'Loading validation rules for this model.';
    if (modelDetailError || !modelDetail)
      return 'Model-specific settings cannot be validated. Retry loading model details.';
    for (const [key, spec] of Object.entries(
      modelMetadata?.request_parameters ?? {}
    )) {
      const current = values[key];
      if (current == null || current === '') continue;
      const label = key.replaceAll('_', ' ');
      if (spec.type === 'boolean') {
        if (typeof current !== 'boolean')
          return `Choose a valid value for ${label}.`;
        continue;
      }
      if (spec.enum) {
        if (!spec.enum.includes(String(current)))
          return `Choose a valid value for ${label}.`;
        continue;
      }
      if (spec.type === 'string') {
        if (
          typeof current !== 'string' ||
          current.length > 1200 ||
          current.includes('\u0000')
        )
          return `${label} must be text of at most 1200 characters without null characters.`;
        continue;
      }
      const number = Number(current);
      if (
        !Number.isFinite(number) ||
        (spec.type === 'integer' && !Number.isSafeInteger(number))
      )
        return `Enter a valid ${spec.type === 'integer' ? 'whole number' : 'number'} for ${label}.`;
      if (spec.minimum != null && number < spec.minimum)
        return `${label} must be at least ${spec.minimum}.`;
      if (spec.maximum != null && number > spec.maximum)
        return `${label} must be at most ${spec.maximum}.`;
      if (spec.exclusive_minimum != null && number <= spec.exclusive_minimum)
        return `${label} must be greater than ${spec.exclusive_minimum}.`;
      if (spec.exclusive_maximum != null && number >= spec.exclusive_maximum)
        return `${label} must be below ${spec.exclusive_maximum}.`;
    }
    return '';
  });
  const voiceMode = $derived(
    selectedTts?.model_voice_modes?.[selectedModel] ??
      String(modelMetadata?.voice_mode ?? '')
  );
  const elevenV4 = $derived(
    section === 'tts' &&
      selectedTts?.adapter === 'elevenlabs_native' &&
      ['eleven_v4', 'eleven_v4_turbo'].includes(selectedModel)
  );
  const elevenVoiceSettings = $derived(
    (effectiveTts.elevenlabs_voice_settings ?? {}) as Record<string, unknown>
  );
  const modelChoices = $derived(
    Array.from(
      new Set([
        ...(selectedTts?.models ?? []),
        ...(selectedModel ? [selectedModel] : [])
      ])
    )
  );
  function modelLabel(id: string) {
    const model = selectedTts?.model_catalog?.find((item) => item.id === id);
    const label = model?.label ?? id;
    return model?.model_lifecycle?.status === 'shut_down'
      ? `${label} (shut down)`
      : label;
  }
  const showGroupedModels = $derived(
    section === 'tts' &&
      audioCpp &&
      (selectedTts?.model_catalog ?? []).some((model) =>
        Boolean(model.family ?? model.catalogue_info?.family)
      )
  );
  const pickerLoadedIds = $derived(
    modelMetadata?.loaded === true && selectedModel ? [selectedModel] : []
  );
  const voiceChoices = $derived.by(() => {
    const usesReferences = ['cloning', 'hybrid', 'optional_cloning'].includes(
      voiceMode
    );
    const catalog =
      selectedTts?.voice_catalogues?.[selectedModel] ??
      (audioCpp && usesReferences ? [] : (selectedTts?.voices ?? []));
    const provider = selectedTts?.id ?? '';
    const names = new Map<string, string>();
    const needsTranscript =
      audioCpp && needsReviewedTranscript(selectedTts, selectedModel);
    const unreviewed = new Set<string>();
    for (const voice of localVoices) {
      const registration = voice.metadata_json?.providers?.[provider];
      const id = String(
        registration?.voice_id ?? registration?.speaker_id ?? ''
      );
      if (
        id &&
        voiceMode !== 'prebuilt' &&
        voiceMode !== 'design' &&
        (voice.available_sample_count ?? voice.sample_count ?? 0) > 0
      ) {
        names.set(id, voice.name);
        if (needsTranscript && !voice.preferred_sample_transcript_reviewed)
          unreviewed.add(id);
      }
    }
    return Array.from(new Set([...catalog, ...names.keys()]))
      .filter(
        (id) =>
          !['gemini', 'vertex_ai'].includes(provider) ||
          voiceSupportsLanguage(
            describeVoice(
              provider,
              id,
              selectedTts?.voice_metadata?.[`${selectedModel}:${id}`]
            ),
            String(effectiveTts.language ?? effectiveTts.target_language ?? '')
          )
      )
      .map((id) => ({
        value: id,
        needsTranscript: unreviewed.has(id),
        label:
          names.get(id) ??
          describeVoice(
            provider,
            id,
            selectedTts?.voice_metadata?.[`${selectedModel}:${id}`]
          ).name
      }));
  });
  const speechLanguages = $derived.by(() => {
    const options = languagesForService(selectedTts?.id ?? '', [], {
      modelId: selectedModel,
      modelCatalog: selectedTts?.model_catalog
    });
    return options.length ? options : LANGUAGE_OPTIONS;
  });
  const allowsPrompt = $derived(
    Boolean(selectedTts?.generation_prompt_models?.includes(selectedModel)) ||
      ['design', 'optional_cloning'].includes(voiceMode)
  );
  onMount(() => {
    if (section === 'tts')
      void sessionApi
        .get(sessionId)
        .then((session) => {
          audiobook = session.workflow_kind === 'audiobook';
        })
        .catch(() => {});
    if (section === 'tts')
      void voiceApi
        .list<VoiceRecord>({ sessionId })
        .then((result) => {
          localVoices = result.items;
        })
        .catch(() => {});
  });
  function changeModel(model: string) {
    override = {
      ...override,
      model,
      xtts_model: model,
      voice: '',
      speaker: ''
    };
  }
  function changeVoice(voice: string) {
    override = {
      ...override,
      // A voice belongs to the model it was chosen for.
      ...(unnamed?.model
        ? { model: unnamed.model, xtts_model: unnamed.model }
        : {}),
      voice,
      speaker: voice
    };
  }
  const entries = $derived(
    Object.entries(payload?.effective ?? {}).sort(([left], [right]) => {
      const order = common[section] ?? [];
      const li = order.indexOf(left),
        ri = order.indexOf(right);
      return (
        (li < 0 ? 999 : li) - (ri < 0 ? 999 : ri) || left.localeCompare(right)
      );
    })
  );
  const providerSetting = (key: string) =>
    key === 'provider_configs' ||
    key === 'use_external_server' ||
    key === 'external_server_url' ||
    key === 'openai_audio_endpoint' ||
    key.endsWith('_base_url') ||
    key.endsWith('_api_key');
  const sectionName = (value: string) =>
    (({ tts: 'TTS', stt: 'STT', rvc: 'RVC' }) as Record<string, string>)[
      value
    ] ?? value.replaceAll('_', ' ');
  const applicable = $derived(
    entries.filter(([key]) => {
      if (!settingApplies(section, key, { ...payload?.effective, ...override }))
        return false;
      if (
        section === 'translation' &&
        ['professional_cleanup', 'max_line_length'].includes(key)
      )
        return false;
      if (section !== 'tts') return true;
      if (
        providerSetting(key) ||
        [
          'speaker',
          'xtts_model',
          'tts_service',
          'audio_cpp_model_settings',
          'voice_mode_version',
          'speech_analysis_preferences',
          'casting_enabled'
        ].includes(key) ||
        key.startsWith('speech_block_')
      )
        return false;
      if (audioCpp)
        return (
          [
            'service',
            'model',
            'voice',
            'language',
            'max_attempts',
            'retry_timeout_seconds',
            'generation_prompt'
          ].includes(key) &&
          (key !== 'voice' || voiceMode !== 'design') &&
          (key !== 'generation_prompt' || allowsPrompt)
        );
      if (key.startsWith('audio_cpp_') || key === 'options') return false;
      if (key === 'generation_prompt') return allowsPrompt;
      if (key === 'tts_batch_size')
        return Boolean(
          selectedTts?.supports_batch_synthesis &&
          selectedTts?.batch_synthesis?.streaming
        );
      if (key === 'tts_concurrent_requests')
        return Boolean(selectedTts?.supports_parallel_synthesis);
      if (key === 'kokoro_default_voices') return selectedTts?.id === 'kokoro';
      const service = String(
        value('service', payload?.effective?.service ?? '')
      ).toLowerCase();
      if (key.startsWith('voxcpm_')) return service.includes('voxcpm');
      if (key.startsWith('fishs2_')) return service.includes('fish');
      if (key.startsWith('voxtral_')) return service.includes('voxtral');
      if (key.startsWith('silero_')) return service.includes('silero');
      if (key.startsWith('chatterbox_')) return service.includes('chatterbox');
      if (key.startsWith('elevenlabs_'))
        return (
          !(elevenV4 && key === 'elevenlabs_voice_settings') &&
          (selectedTts?.adapter === 'elevenlabs_native' ||
            service.includes('elevenlabs'))
        );
      if (
        key.startsWith('xtts_') ||
        [
          'temperature',
          'length_penalty',
          'repetition_penalty',
          'top_k',
          'top_p',
          'do_sample',
          'num_beams',
          'enable_text_splitting',
          'stream_chunk_size',
          'gpt_cond_len',
          'gpt_cond_chunk_len',
          'max_ref_len',
          'sound_norm_refs',
          'overlap_wav_len'
        ].includes(key)
      )
        return service.includes('xtts');
      if (key.startsWith('openai_audio_'))
        return (
          service.includes('openai') ||
          service.includes('gemini') ||
          service.includes('custom')
        );
      return true;
    })
  );
  const visible = $derived(
    applicable.filter(
      ([key]) => advanced || (common[section] ?? []).includes(key)
    )
  );
  const stageResearchSection = $derived(
    section === 'correction' || section === 'translation'
  );
  const translationBackend = $derived(
    String(value('backend', payload?.effective?.backend ?? 'llm')).toLowerCase()
  );
  const translationLlmOnlyKeys = new Set([
    'model_name',
    'reasoning_effort',
    'llm_concurrent_calls',
    'timing_context_mode',
    'substantial_gap_ms',
    'instructions',
    'glossary',
    'glossary_enabled',
    'context',
    'context_before',
    'context_after',
    'char_limit',
    'max_segments_per_batch',
    'no_remove_subtitles',
    'request_timeout_seconds'
  ]);
  const standardVisible = $derived(
    visible
      .filter(([key]) => !key.startsWith('web_research_'))
      .filter(
        ([key]) =>
          section !== 'translation' ||
          translationBackend !== 'deepl' ||
          !translationLlmOnlyKeys.has(key)
      )
  );
  const researchVisible = $derived(
    applicable.filter(
      ([key]) =>
        key.startsWith('web_research_') &&
        key !== 'web_research_enabled' &&
        (advanced || (common[section] ?? []).includes(key))
    )
  );
  const researchEnabled = $derived(
    Boolean(
      value(
        'web_research_enabled',
        payload?.effective?.web_research_enabled ?? false
      )
    )
  );
  const deepLResearchConflict = $derived(
    section === 'translation' &&
      translationBackend === 'deepl' &&
      researchEnabled
  );
  const deterministicText = $derived(
    applicable
      .filter(([key]) => !key.startsWith('llm_'))
      .filter(
        ([key]) =>
          advanced ||
          [
            'enable_sentence_splitting',
            'max_sentence_length',
            'audiobook_sentence_packing',
            'audiobook_sentence_packing_threshold',
            'enable_sentence_appending',
            'enable_nemo_normalization',
            'normalize_all_caps',
            'apply_reviewed_pronunciations'
          ].includes(key)
      )
  );
  const llmText = $derived(
    applicable
      .filter(
        ([key]) =>
          key.startsWith('llm_') ||
          key.startsWith('speech_') ||
          [
            'tts_optimization_model',
            'combined_prompt',
            'first_prompt',
            'second_prompt',
            'third_prompt'
          ].includes(key)
      )
      .filter(([key]) => {
        if (
          ['llm_tts_optimization', 'llm_tts_document_optimization'].includes(
            key
          )
        )
          return true;
        if (
          !value(
            'llm_tts_optimization',
            payload?.effective?.llm_tts_optimization
          ) &&
          !value(
            'llm_tts_document_optimization',
            payload?.effective?.llm_tts_document_optimization
          )
        )
          return false;
        const storedPlanningMode = String(
          value(
            'speech_optimization_mode',
            payload?.effective?.speech_optimization_mode ?? 'guarded'
          )
        );
        const planningMode =
          storedPlanningMode === 'legacy' ? 'guarded' : storedPlanningMode;
        if (key === 'speech_plan_min_retention')
          return planningMode === 'flexible';
        if (
          [
            'llm_multi_stage',
            'combined_prompt',
            'first_prompt',
            'second_prompt',
            'third_prompt'
          ].includes(key) &&
          planningMode !== 'legacy'
        )
          return false;
        if (key === 'speech_plan_save_proposals' && planningMode === 'legacy')
          return false;
        const divided = Boolean(
          value('llm_multi_stage', payload?.effective?.llm_multi_stage)
        );
        if (['first_prompt', 'second_prompt', 'third_prompt'].includes(key))
          return divided;
        if (key === 'combined_prompt') return !divided;
        return true;
      })
  );
  async function load() {
    loadError = '';
    try {
      payload = await sessionApi.settings(sessionId, section);
    } catch (caught) {
      loadError = errorMessage(caught);
      return;
    }
    override = { ...(payload.override ?? {}), ...initialOverride };
    if (
      section === 'text' &&
      String(
        override.speech_optimization_mode ??
          payload?.effective?.speech_optimization_mode ??
          'guarded'
      ) === 'legacy'
    ) {
      override = { ...override, speech_optimization_mode: 'guarded' };
      message =
        'The retired speech optimizer will migrate to Guarded when you save.';
    }
    if (Object.keys(initialOverride).length)
      message = 'Unsaved changes from the stage editor are ready to review.';
  }
  async function save() {
    if (modelTuningError) return;
    saving = true;
    message = '';
    try {
      narrationSettings?.validate();
      if (section === 'tts')
        override = Object.fromEntries(
          Object.entries(override).filter(([key]) => !providerSetting(key))
        );
      payload = await sessionApi.saveSettings(
        sessionId,
        section,
        payload!.revision,
        override
      );
      override = { ...payload.override };
      await narrationSettings?.persist();
      if (section === 'tts') notifySessionFlowChange(sessionId);
      message = 'Saved for this project.';
      await onpersisted?.(payload);
    } catch (caught) {
      message = errorMessage(caught);
    } finally {
      saving = false;
    }
  }
  async function reset() {
    confirmReset = false;
    saving = true;
    message = '';
    try {
      payload = await sessionApi.saveSettings(
        sessionId,
        section,
        payload!.revision,
        {}
      );
      override = {};
      message = 'Reverted to workspace defaults.';
      await onpersisted?.(payload);
    } catch (caught) {
      message = errorMessage(caught);
    } finally {
      saving = false;
    }
  }
  async function saveAsDefaults() {
    if (!canManageDefaults) return;
    if (modelTuningError) return;
    saving = true;
    message = '';
    try {
      const promoted =
        section === 'tts'
          ? Object.fromEntries(
              Object.entries(override).filter(([key]) => !providerSetting(key))
            )
          : override;
      const defaults = await sessionApi.defaults(section, { sessionId });
      if (!defaults.can_manage || !defaults.workspace_id)
        throw new Error('Workspace managers can change these defaults.');
      await sessionApi.saveDefaults(
        section,
        defaults.revision,
        promoteToDefaults(defaults.value ?? {}, promoted),
        defaults.workspace_id
      );
      payload = await sessionApi.saveSettings(
        sessionId,
        section,
        payload!.revision,
        Object.fromEntries(
          Object.entries(override).filter(
            ([key]) => !Object.prototype.hasOwnProperty.call(promoted, key)
          )
        )
      );
      override = { ...payload.override };
      message = 'Saved as workspace defaults.';
      await onpersisted?.(payload);
    } catch (caught) {
      message = errorMessage(caught);
    } finally {
      saving = false;
    }
  }
  load();
</script>

{#if confirmReset}<ChoiceDialog
    title="Go back to the default settings?"
    description="Every setting in this section goes back to the workspace defaults for this project. You cannot undo this."
    oncancel={() => (confirmReset = false)}
    choices={[{ label: 'Revert to defaults', primary: true, onselect: reset }]}
  />{/if}
{#snippet modelDetailStatus()}
  {#if section === 'tts' && audioCpp && selectedModel}
    {#if modelDetailLoading}
      <p class="muted mt-4 text-xs" role="status">
        Loading controls for the selected model…
      </p>
    {:else if modelDetailError}
      <div class="mt-4 text-sm text-[var(--danger)]" role="alert">
        Could not load model details: {modelDetailError}
        <button
          type="button"
          class="tool ml-2"
          onclick={() => (modelDetailRetry += 1)}
        >
          Retry model details
        </button>
      </div>
    {/if}
  {/if}
{/snippet}

{#snippet panelActions()}
  {#if section === 'tts'}<a
      href="/providers?tab=speech&speech=external"
      class="tool"><ExternalLink size={14} /> Speech services</a
    >{/if}<button
    onclick={() => (confirmReset = true)}
    disabled={!payload || saving || !Object.keys(override).length}
    class="tool"><RotateCcw size={14} /> Revert to defaults</button
  ><button
    onclick={saveAsDefaults}
    disabled={!canManageDefaults ||
      !payload ||
      saving ||
      deepLResearchConflict ||
      Boolean(modelTuningError) ||
      !Object.keys(override).length}
    title={!canManageDefaults
      ? 'Workspace managers can change shared defaults.'
      : deepLResearchConflict
        ? 'Resolve the translation backend and web research conflict first.'
        : ''}
    class="tool"><Save size={14} /> Save as defaults</button
  ><button
    onclick={save}
    disabled={!payload ||
      saving ||
      deepLResearchConflict ||
      Boolean(modelTuningError)}
    title={deepLResearchConflict
      ? 'Resolve the translation backend and web research conflict first.'
      : ''}
    class="tool bg-[var(--accent)] text-white"
    ><Save size={14} /> {saving ? 'Saving…' : 'Save'}</button
  >
{/snippet}

<!-- Busy while content that changes the panel's height is still loading. -->
<svelte:element
  this={collapsible ? 'details' : 'section'}
  class="surface settings-panel rounded-2xl p-5"
  open={collapsible && initiallyOpen ? true : undefined}
  aria-busy={(!payload && !loadError) ||
  ttsCatalogueLoading ||
  modelDetailLoading
    ? 'true'
    : undefined}
>
  {#if collapsible}
    <summary class="flex cursor-pointer list-none items-start gap-4">
      <span class="min-w-0 flex-1">
        <span class="section-label block">{sectionName(section)}</span>
        <span class="mt-1 block text-xl font-semibold">{title}</span>
        {#if description}<span class="muted mt-2 block max-w-2xl text-sm">
            {description}
          </span>{/if}
      </span>
      <ChevronDown class="settings-chevron muted mt-1" size={18} />
    </summary>
    <div
      class="mt-5 flex flex-wrap justify-end gap-2 border-t border-[var(--line)] pt-5"
    >
      {@render panelActions()}
    </div>
  {:else}
    <div class="flex flex-wrap items-start justify-between gap-4">
      <div>
        <h2 class="mt-1 text-xl font-semibold">{title}</h2>
        {#if description}<p class="muted mt-2 max-w-2xl text-sm">
            {description}
          </p>{/if}
      </div>
      <div class="flex flex-wrap gap-2">
        {@render panelActions()}
      </div>
    </div>
  {/if}
  {#if payload}
    {#if section === 'subtitles'}
      <SubtitleLimitsSummary
        automatic={Boolean(
          value(
            'language_defaults',
            payload.effective.language_defaults ?? true
          )
        )}
        profiles={payload.subtitle_automatic_profiles}
        chars={Number(
          value('max_chars_per_line', payload.effective.max_chars_per_line)
        )}
        cps={Number(value('max_cps', payload.effective.max_cps))}
        lines={Number(value('max_lines', payload.effective.max_lines))}
      />
    {/if}
    {#if section === 'text'}
      <div class="mt-5 grid gap-5 xl:grid-cols-2">
        <details
          class="settings-group rounded-2xl border border-[var(--line)] p-4"
        >
          <summary class="flex cursor-pointer list-none items-start gap-3">
            <span class="min-w-0 flex-1">
              <span class="block text-sm font-semibold">
                Segmentation and deterministic processing
              </span>
              <span class="muted mt-1 block text-xs leading-relaxed">
                Creates generation units, paragraph boundaries, and predictable
                text normalization without an LLM or provider cost.
              </span>
            </span>
            <ChevronDown class="settings-chevron muted mt-0.5" size={16} />
          </summary>
          <div class="mt-4 grid gap-4 sm:grid-cols-2">
            {#each deterministicText as [key, fallback]}<div>
                <SettingField
                  {section}
                  keyName={key}
                  value={value(key, fallback)}
                  onchange={(next) => set(key, next)}
                  compact
                />{#if Object.prototype.hasOwnProperty.call(override, key)}<span
                    class="mt-1 block text-[.65rem] text-[var(--accent)]"
                    >Project override</span
                  >{:else}<span class="muted mt-1 block text-[.65rem]"
                    >Inherited</span
                  >{/if}{#if key === 'apply_reviewed_pronunciations'}<span
                    class="muted mt-2 block text-[.68rem] leading-relaxed"
                    >Applies reviewed entries from the Pronunciation Library
                    directly to TTS text, even when LLM speech planning is off.
                    Display text stays unchanged.</span
                  >{/if}
              </div>{/each}
          </div>
        </details>
        <details
          class="rounded-2xl border border-[var(--line)] bg-[var(--accent-soft)] p-4"
        >
          <summary class="flex cursor-pointer list-none items-start gap-3">
            <span class="min-w-0 flex-1">
              <span class="flex items-center gap-2 text-sm font-semibold">
                <ShieldCheck size={16} /> Optional LLM speech planning
              </span>
              <span class="muted mt-1 block text-xs leading-relaxed">
                Guarded mode asks for typed decisions over stable spans;
                flexible mode may revise the complete speech sentence behind
                protected placeholders. Both preserve display text and validate
                the result before synthesis. Reviewed pronunciation entries are
                applied by the deterministic setting above, with or without an
                LLM.
              </span>
            </span>
            <ChevronDown class="settings-chevron muted mt-0.5" size={16} />
          </summary>
          <div class="mt-4 grid gap-4">
            {#each llmText as [key, fallback]}<div>
                <SettingField
                  {section}
                  keyName={key}
                  value={value(key, fallback)}
                  onchange={(next) => set(key, next)}
                  compact
                /><span
                  class="mt-1 block text-[.65rem] text-[var(--accent)]"
                  class:muted={!Object.prototype.hasOwnProperty.call(
                    override,
                    key
                  )}
                  >{Object.prototype.hasOwnProperty.call(override, key)
                    ? 'Project override'
                    : 'Inherited'}</span
                >
              </div>{/each}
          </div>
          {#if researchEnabled}<p class="muted mt-3 text-[.68rem]">
              Web research settings belong to correction and translation; speech
              planning uses only the reviewed pronunciation library.
            </p>{/if}
        </details>
      </div>
      <button
        onclick={() => (advanced = !advanced)}
        class="muted mt-5 flex items-center gap-1 text-xs font-semibold"
        ><ChevronDown class={advanced ? 'rotate-180' : ''} size={14} />{advanced
          ? 'Hide'
          : 'Show'} advanced deterministic settings</button
      >
    {:else if stageResearchSection}
      <div class="mt-5 grid gap-4 sm:grid-cols-2 xl:grid-cols-3">
        {#each standardVisible as [key, fallback]}
          <div>
            <SettingField
              {section}
              keyName={key}
              value={value(key, fallback)}
              onchange={(next) => set(key, next)}
              compact
            />
            {#if Object.prototype.hasOwnProperty.call(override, key)}<span
                class="mt-1 block text-[.65rem] text-[var(--accent)]"
                >Project override</span
              >{:else}<span class="muted mt-1 block text-[.65rem]"
                >Inherited</span
              >{/if}
          </div>
        {/each}
      </div>
      <section class:enabled={researchEnabled} class="research-card mt-5">
        <div class="flex flex-wrap items-start gap-4">
          <span
            class="grid size-10 shrink-0 place-items-center rounded-xl bg-[var(--accent-soft)] text-[var(--accent)]"
            ><Globe2 size={19} /></span
          >
          <div class="min-w-0 flex-1">
            <div class="text-sm font-semibold">Bounded web research</div>
            <p class="muted mt-1 max-w-3xl text-xs leading-relaxed">
              Before {section}, the selected LLM may ask Jina to search and
              extract a small number of pages. Pandrator keeps a source ledger,
              rejects unsourced evidence, and treats page content as untrusted.
            </p>
          </div>
          <a href="/providers?tab=credentials" class="tool"
            ><ExternalLink size={14} /> Jina API key</a
          >
        </div>
        <div class="mt-4 max-w-sm">
          <SettingField
            {section}
            keyName="web_research_enabled"
            value={researchEnabled}
            onchange={(next) => set('web_research_enabled', next)}
            compact
          /><span
            class="mt-1 block text-[.65rem] text-[var(--accent)]"
            class:muted={!Object.prototype.hasOwnProperty.call(
              override,
              'web_research_enabled'
            )}
            >{Object.prototype.hasOwnProperty.call(
              override,
              'web_research_enabled'
            )
              ? 'Project override'
              : 'Inherited'}</span
          >
        </div>
        {#if deepLResearchConflict}<div
            class="mt-4 flex gap-2 rounded-xl bg-amber-500/10 p-3 text-xs text-amber-700"
          >
            <TriangleAlert class="mt-0.5 shrink-0" size={14} />Web research can
            augment the LLM translation backend only. Choose LLM translation or
            turn research off before saving.
          </div>{/if}
        {#if researchEnabled}
          <div
            class="mt-5 grid gap-4 border-t border-[var(--line)] pt-5 sm:grid-cols-2 xl:grid-cols-3"
          >
            {#each researchVisible as [key, fallback]}
              <div>
                <SettingField
                  {section}
                  keyName={key}
                  value={value(key, fallback)}
                  onchange={(next) => set(key, next)}
                  compact
                /><span
                  class="mt-1 block text-[.65rem] text-[var(--accent)]"
                  class:muted={!Object.prototype.hasOwnProperty.call(
                    override,
                    key
                  )}
                  >{Object.prototype.hasOwnProperty.call(override, key)
                    ? 'Project override'
                    : 'Inherited'}</span
                >
              </div>
            {/each}
          </div>
        {/if}
      </section>
      {@render modelDetailStatus()}
      {#if section === 'tts'}<ProviderModelLifecycleNotice
          lifecycle={modelMetadata?.model_lifecycle}
        />{/if}
      {#if section === 'tts' && audioCpp && modelMetadata?.catalogue_info}
        <div class="mt-4 rounded-xl border border-[var(--line)] p-3">
          <AudioCppModelDetails model={modelMetadata.catalogue_info} />
          <a
            class="mt-3 inline-block text-xs font-semibold text-[var(--accent)]"
            href="/models">Compare audio.cpp models</a
          >
        </div>
      {/if}
      {#if section === 'tts' && audioCpp && modelMetadata?.request_parameters}
        <AudioCppModelSettings
          model={selectedModel}
          parameters={modelMetadata.request_parameters}
          settings={effectiveTts}
          overrides={modelTuningMap(override.audio_cpp_model_settings)}
          onchange={(map) => set('audio_cpp_model_settings', map)}
        />
      {/if}
      {#if elevenV4}
        <div class="mt-4">
          <ElevenLabsModelSettings
            model={selectedModel}
            value={elevenVoiceSettings}
            onchange={(value) => set('elevenlabs_voice_settings', value)}
          />
        </div>
      {/if}
      {#if section === 'tts'}<p class="muted mt-4 text-xs">
          Speech-block boundaries are configured in the <a
            class="font-semibold text-[var(--accent)]"
            href={`/sessions/${sessionId}`}>speech plan</a
          >.
        </p>{/if}
      {#if applicable.length > (common[section]?.length ?? 0)}<button
          onclick={() => (advanced = !advanced)}
          class="muted mt-5 flex items-center gap-1 text-xs font-semibold"
          ><ChevronDown
            class={advanced ? 'rotate-180' : ''}
            size={14}
          />{advanced ? 'Hide' : 'Show'} advanced settings and research budgets</button
        >{/if}
    {:else}
      <div class="mt-5 grid gap-4 sm:grid-cols-2 xl:grid-cols-3">
        {#each visible as [key, fallback]}
          <div>
            {#if section === 'tts' && key === 'service'}<TtsServiceSelect
                {sessionId}
                compact
                value={String(value(key, fallback) ?? '')}
                onloaded={(services) => {
                  ttsServices = services;
                }}
                onloading={(loading) => {
                  ttsCatalogueLoading = loading;
                }}
                onchange={(next, resetSelection) => {
                  const changed = next !== String(value(key, fallback));
                  set(key, next);
                  set('tts_service', next);
                  if (changed || resetSelection) {
                    for (const field of [
                      'model',
                      'xtts_model',
                      'voice',
                      'speaker'
                    ])
                      set(field, '');
                  }
                }}
              />{:else if section === 'tts' && key === 'model' && showGroupedModels}
              <LocalModelPicker
                id="tts-model-picker"
                label="Model"
                value={selectedModel}
                catalog={selectedTts?.model_catalog ?? []}
                listedIds={selectedTts?.models ?? []}
                loadedIds={pickerLoadedIds}
                modelVoiceModes={selectedTts?.model_voice_modes ?? {}}
                onchange={changeModel}
              />{:else if section === 'tts' && key === 'model' && modelChoices.length}
              <label class="block text-xs font-semibold"
                >Model<select
                  class="tts-field"
                  value={selectedModel}
                  onchange={(event) => changeModel(event.currentTarget.value)}
                  ><option value="">Choose a model</option
                  >{#each modelChoices as model}<option value={model}
                      >{modelLabel(model)}</option
                    >{/each}</select
                ></label
              >
            {:else if section === 'tts' && key === 'voice' && selectedTts}
              <label class="block text-xs font-semibold"
                >Voice<select
                  class="tts-field"
                  value={String(effectiveTts.voice ?? '')}
                  onchange={(event) => changeVoice(event.currentTarget.value)}
                  ><option value=""
                    >{voiceMode === 'optional_cloning'
                      ? 'Use speech direction'
                      : standardVoice
                        ? `Standard voice (${standardVoice})`
                        : 'Choose a voice'}</option
                  >{#if effectiveTts.voice && !voiceChoices.some((voice) => voice.value === effectiveTts.voice)}<option
                      value={String(effectiveTts.voice)}
                      >{String(effectiveTts.voice)}</option
                    >{/if}{#each voiceChoices as voice}<option
                      value={voice.value}
                      >{voice.label}{voice.needsTranscript
                        ? ' · transcript needed'
                        : ''}</option
                    >{/each}</select
                ></label
              >
              {#if voiceChoices.some((voice) => voice.needsTranscript && voice.value === effectiveTts.voice)}<p
                  class="mt-1 text-xs text-[var(--warning)]"
                  role="status"
                >
                  This voice has no reviewed transcript, so this model will
                  refuse to speak with it. Review it in the Voice Library.
                </p>{/if}
              <a
                class="mt-2 inline-block text-xs font-semibold text-[var(--accent)]"
                href="/voices">Manage Voice Library</a
              >
            {:else if section === 'tts' && key === 'language'}
              <label class="block text-xs font-semibold"
                >Language<select
                  class="tts-field"
                  value={String(effectiveTts.language ?? '')}
                  onchange={(event) =>
                    set('language', event.currentTarget.value)}
                  >{#if effectiveTts.language && !speechLanguages.some((language) => language.value === effectiveTts.language)}<option
                      value={String(effectiveTts.language)}
                      >{String(effectiveTts.language)} · saved</option
                    >{/if}{#each speechLanguages as language}<option
                      value={language.value}>{language.label}</option
                    >{/each}</select
                ></label
              >
            {:else}<SettingField
                {section}
                keyName={key}
                value={value(key, fallback)}
                onchange={(next) => set(key, next)}
                compact
              />{/if}
            {#if Object.prototype.hasOwnProperty.call(override, key)}<span
                class="mt-1 block text-[.65rem] text-[var(--accent)]"
                >Project override</span
              >{:else}<span class="muted mt-1 block text-[.65rem]"
                >Inherited</span
              >{/if}
          </div>
        {/each}
      </div>
      {@render modelDetailStatus()}
      {#if section === 'tts'}<ProviderModelLifecycleNotice
          lifecycle={modelMetadata?.model_lifecycle}
        />{/if}
      {#if section === 'tts' && audioCpp && modelMetadata?.catalogue_info}
        <div class="mt-4 rounded-xl border border-[var(--line)] p-3">
          <AudioCppModelDetails model={modelMetadata.catalogue_info} />
          <a
            class="mt-3 inline-block text-xs font-semibold text-[var(--accent)]"
            href="/models">Compare audio.cpp models</a
          >
        </div>
      {/if}
      {#if section === 'tts' && audioCpp && modelMetadata?.request_parameters}
        <AudioCppModelSettings
          model={selectedModel}
          parameters={modelMetadata.request_parameters}
          settings={effectiveTts}
          overrides={modelTuningMap(override.audio_cpp_model_settings)}
          onchange={(map) => set('audio_cpp_model_settings', map)}
        />
      {/if}
      {#if elevenV4}
        <div class="mt-4">
          <ElevenLabsModelSettings
            model={selectedModel}
            value={elevenVoiceSettings}
            onchange={(value) => set('elevenlabs_voice_settings', value)}
          />
        </div>
      {/if}
      {#if section === 'tts'}<p class="muted mt-4 text-xs">
          Speech-block boundaries are configured in the <a
            class="font-semibold text-[var(--accent)]"
            href={`/sessions/${sessionId}`}>speech plan</a
          >.
        </p>{/if}
      {#if applicable.length > (common[section]?.length ?? 0)}<button
          onclick={() => (advanced = !advanced)}
          class="muted mt-5 flex items-center gap-1 text-xs font-semibold"
          ><ChevronDown
            class={advanced ? 'rotate-180' : ''}
            size={14}
          />{advanced ? 'Hide' : 'Show'} advanced settings</button
        >{/if}
    {/if}
  {:else if loadError}
    <div class="mt-4 text-sm text-[var(--danger)]" role="alert">
      Could not load these settings: {loadError}
      <button type="button" class="tool ml-2" onclick={() => void load()}>
        Retry
      </button>
    </div>
  {:else}
    <p class="muted mt-4 text-sm" role="status">Loading settings…</p>
  {/if}
  {#if modelTuningError}<p
      class="mt-4 text-sm text-[var(--danger)]"
      role="alert"
    >
      {modelTuningError}
    </p>{/if}
  {#if audiobook && section === 'tts'}
    <div class="mt-5">
      <NarrationPlanSettings
        bind:this={narrationSettings}
        {sessionId}
        ttsOverride={override}
        embedded
      />
    </div>
  {/if}
  {#if message}<p
      class="mt-4 text-xs"
      class:text-[var(--danger)]={message.includes('invalid') ||
        message.includes('changed')}
    >
      {message}
    </p>{/if}
</svelte:element>

<style>
  .tts-field {
    display: block;
    margin-top: 0.4rem;
    width: 100%;
    border: 1px solid var(--line);
    border-radius: 0.72rem;
    background: var(--paper);
    color: var(--ink);
    padding: 0.65rem 0.72rem;
    font-weight: 400;
  }
  .tool {
    display: flex;
    align-items: center;
    gap: 0.35rem;
    border: 1px solid var(--line);
    border-radius: 0.65rem;
    padding: 0.5rem 0.65rem;
    font-size: 0.7rem;
    font-weight: 700;
  }
  .research-card {
    border: 1px solid var(--line);
    border-radius: 1rem;
    background: color-mix(in srgb, var(--paper-strong) 86%, transparent);
    padding: 1rem;
  }
  .research-card.enabled {
    border-color: color-mix(in srgb, var(--accent) 38%, var(--line));
    box-shadow: inset 0 0 0 1px
      color-mix(in srgb, var(--accent) 7%, transparent);
  }
  details > summary::-webkit-details-marker {
    display: none;
  }
  :global(.settings-chevron) {
    flex: 0 0 auto;
    transition: transform 0.15s ease;
  }
  details[open] > summary :global(.settings-chevron) {
    transform: rotate(180deg);
  }
</style>
