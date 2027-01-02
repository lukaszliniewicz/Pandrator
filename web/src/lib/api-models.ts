import type { JobStatus } from './job-status';
import type { AudioCppModelInfo } from './audio-cpp-catalogue';
import type { PassageStructure } from './passage-structure';
import type { LanguageSupport } from './language-registry';
import type { SpeechCapabilities } from './speech-support';

export type LoadState =
  'idle' | 'loading' | 'ready' | 'empty' | 'stale' | 'failed';

export type ItemPage<T> = {
  items: T[];
};

export type SessionRecord = {
  id: string;
  project_id?: string;
  workspace_id?: string;
  workspace_name?: string | null;
  workspace_role?: 'owner' | 'manager' | 'member' | null;
  allowed_actions?: string[];
  name: string;
  storage_key: string;
  workflow_kind: 'audiobook' | 'subtitles' | 'voiceover' | 'media_edit';
  source_language: string;
  target_language: string | null;
  workflow_preset: string;
  interface_mode?: 'simple' | 'advanced';
  included_stages_json: string[];
  status: string;
  revision: number;
  created_at: string;
  updated_at: string;
  trashed_at?: string | null;
  purge_after?: string | null;
  translation_project?: {
    id: string;
    name: string;
    source_session_id: string;
    role: 'source' | 'branch';
    target_language?: string;
  } | null;
};

type MediaEditWord = {
  text: string;
  start_ms: number;
  end_ms: number;
  confidence?: number | null;
};

type MediaEditCue = {
  id: string;
  start_ms: number;
  end_ms: number;
  text: string;
  speaker?: string | null;
  words: MediaEditWord[];
  timing_confidence?: number | null;
  timing_source: string;
  timing_flags?: (
    | 'cue_overlap'
    | 'incomplete_word_coverage'
    | 'word_overlap'
    | 'word_order_conflict'
  )[];
};

type MediaEditTimingDiagnostics = {
  cue_overlap_events: number;
  word_overlap_events: number;
  word_order_conflicts: number;
  affected_cue_count: number;
};

export type MediaEditRange = {
  id: string;
  start_ms: number;
  end_ms: number;
  label?: string | null;
};

type MediaEditArtifact = {
  id: string;
  role: string;
  kind: string;
  filename: string;
  content_url: string;
  content_hash?: string | null;
};

export type MediaEditPlan = {
  plan_id: string;
  revision_id: string;
  revision: number;
  parent_revision_id?: string | null;
  source_media_artifact: MediaEditArtifact;
  editorial_transcript_artifact: MediaEditArtifact;
  timing_artifact?: MediaEditArtifact | null;
  duration_ms: number;
  instructions: string;
  keep_ranges: MediaEditRange[];
  cues: MediaEditCue[];
  timing_diagnostics?: MediaEditTimingDiagnostics;
  evidence: {
    warnings?: string[];
    alignment_coverage?: number;
    alignment_confidence?: number;
    [key: string]: unknown;
  };
  operation: Record<string, unknown>;
  reviewed: boolean;
  content_hash: string;
  created_at: string;
};

export type MediaEditState = {
  session_id: string;
  workflow_kind: 'media_edit';
  readiness: {
    ready: boolean;
    source_media_artifact?: MediaEditArtifact | null;
    external_transcript_artifact?: MediaEditArtifact | null;
    transcription_artifact?: MediaEditArtifact | null;
    timing_artifact?: MediaEditArtifact | null;
  };
  plan?: MediaEditPlan | null;
  /** The files of the current plan, once it was rendered. */
  rendered?: {
    media: MediaEditArtifact;
    subtitles?: MediaEditArtifact | null;
    duration_ms: number;
  } | null;
};

type MediaEditDispatchBatch = {
  id: string;
  batch_ordinal: number;
  status: string;
  lease_expires_at?: string | null;
  accepted_at?: string | null;
};

export type MediaEditDispatchRun = {
  id: string;
  session_id: string;
  kind: 'media_edit';
  source_revision_id: string;
  source_revision_number: number;
  source_content_hash: string;
  instructions: string;
  status: string;
  batch_count: number;
  total_batches?: number;
  completed_batch_count: number;
  remaining_batch_count?: number;
  result_revision_id?: string | null;
  error_code?: string | null;
  error_message?: string | null;
  created_at: string;
  updated_at: string;
  batches?: MediaEditDispatchBatch[];
};

export type ForkedSessionRecord = SessionRecord & {
  forked_from_session_id: string;
  checkpoint_artifact_id: string;
  copied_stages: string[];
  copied_media_artifact_ids: string[];
};

export type BranchHold = {
  id: string;
  revision: number;
  holder: string;
  ref: string;
  label: string;
  created_at: string;
  expires_at: string | null;
  released_at: string | null;
  attribution: Record<string, unknown>;
};

export type TranslationProjectBranch = {
  id: string;
  session_id: string;
  name: string;
  target_language: string;
  workflow_kind: 'subtitles' | 'voiceover';
  source_checkpoint_artifact_id: string;
  source_checkpoint_role?: string;
  source_content_hash: string;
  status: string;
  trashed_at: string | null;
  translation_artifact_id: string | null;
  holds?: BranchHold[];
  translation_status: 'ready' | 'running' | 'completed' | 'stale';
  active_translation_run_id: string | null;
  effective_target_language?: string;
  target_language_matches_settings?: boolean;
  settings?: { tts: ProjectSettings; subtitles: ProjectSettings };
  readiness?: {
    translation: ProjectReadiness;
    review: ProjectReadiness;
    voice: ProjectReadiness;
    speech_plan: ProjectReadiness;
    generation: ProjectReadiness;
    exports: { configured: ProjectReadiness; subtitles: ProjectReadiness };
    tts_route?: {
      service?: string | null;
      model?: string | null;
      voice?: string | null;
      /** Taken over from defaults, and nobody knows that it speaks this language. */
      to_confirm?: boolean;
    };
  };
};

export type ProjectReadiness = {
  status: string;
  reasons?: string[];
  active_job_id?: string | null;
  job_id?: string | null;
  progress?: number | null;
  progress_detail?: string | null;
  failure?: { code?: string | null; message?: string | null } | null;
  coverage_unverified?: boolean;
  artifact_ids?: string[];
  /** Work of an assistant: at it, or left for a day. */
  active_dispatch_run_id?: string | null;
  idle_dispatch_run_id?: string | null;
};

type ProjectSettings = {
  origin: string;
  effective: Record<string, unknown>;
  settings_hash: string;
  revision: number;
  global_revision: number;
  provider_id?: string | null;
  model_id?: string | null;
  provenance: Record<string, Record<string, unknown>>;
};

export type ProjectOperation = {
  id: string;
  project_id: string;
  action: 'translate' | 'generate' | 'export' | 'refresh_outputs';
  export_kind: 'configured' | 'subtitles';
  status: string;
  preview_digest: string;
  expired: boolean;
  expires_at: string;
  child_job_count: number;
  eligible_count: number;
  children: {
    branch_id: string;
    session_id?: string;
    session_deleted?: boolean;
    target_language: string;
    state: string;
    eligible: boolean;
    reason?: string;
    job_id?: string;
    progress?: number;
    error?: { message?: string | null } | null;
    manual_resume_required?: boolean;
    result?: { artifact_id: string; download_url?: string };
    retained?: { result?: { artifact_id: string; download_url?: string } };
    preview?: Record<string, unknown> & {
      required_confirmations?: string[];
      downloads?: unknown[];
      mode?: 'missing' | 'all';
      blocks_total?: number;
      blocks_to_generate?: number;
      external_services?: { provider?: string; base_url?: string | null }[];
      warnings?: unknown[];
    };
  }[];
};

export type ProjectExportManifest = {
  manifest_digest: string;
  manifest: {
    manifest_version: number;
    project_id: string;
    project_name: string;
    project_revision: number;
    operation_id: string;
    complete: boolean;
    blocked_reasons?: string[];
    languages: {
      branch_id: string;
      language: string;
      state: string;
      reason?: string | null;
      artifacts: {
        artifact_id: string;
        sha256: string;
        size_bytes: number;
        output_kind: string;
        filename: string;
      }[];
    }[];
  };
};

export type ProjectExportBundle = {
  status: string;
  job_id: string;
  manifest_digest: string;
  artifact_id?: string;
  content_url?: string;
  manifest_content_url?: string;
};

export type TranslationProject = {
  id: string;
  name: string;
  source_session_id: string;
  source_session_name: string;
  source_language: string;
  checkpoint_artifact_id: string;
  checkpoint_role?: string;
  source_content_hash: string;
  source_media_edit_revision_id: string | null;
  source_media_edit_content_hash: string | null;
  revision: number;
  created_at: string;
  branches: TranslationProjectBranch[];
  source_status?: {
    source_changed: boolean;
    reasons: string[];
    current_checkpoint?: {
      artifact_id: string | null;
      role?: string | null;
      state?: string | null;
    };
    pinned_checkpoint: {
      artifact_id: string;
      revision_id?: string | null;
      created_at?: string | null;
      revision_created_at?: string | null;
      content_hash: string;
    };
  };
};

export type MultilingualSetup = {
  target_languages: string[];
  generate_voiceover: boolean;
  keep_source_subtitles: boolean;
  carry_source_subtitle_settings?: boolean;
};

export type GenerationActivitySummary = {
  id: string;
  status: string;
  progress: number;
  progress_detail: string | null;
  job_id?: string | null;
  usage?: UsageSummary | null;
};

export type GenerationSummary = {
  session_id: string;
  plan_revision_id: string | null;
  plan_source_role?: string | null;
  total: number;
  included_total: number;
  /** Passages whose selected recording says an older text. */
  changed_after_recording?: number;
  active_run: GenerationActivitySummary | null;
  assembly: GenerationActivitySummary | null;
};

export type TranslationProjectPayload = {
  project: TranslationProject | null;
  setup: MultilingualSetup | null;
  setup_state:
    | 'none'
    | 'awaiting_source'
    | 'awaiting_correction'
    | 'blocked'
    | 'ready'
    | 'active';
  setup_blocked_reason: string | null;
  correction_checkpoint_artifact_id: string | null;
  source_checkpoint_artifact_id?: string | null;
};

export type JobRecord = {
  id: string;
  kind: string;
  session_id?: string | null;
  project?: {
    id: string;
    name: string | null;
    available: boolean;
    trashed: boolean;
  } | null;
  generation_run_id?: string | null;
  workflow_run_id?: string | null;
  payload_json?: Record<string, unknown>;
  result_json?: Record<string, unknown> | null;
  external_effect?: {
    operation: 'voice.publish' | 'voice.unpublish' | 'voice.google_design';
    state: 'prepared' | 'dispatching' | 'uncertain' | 'completed' | 'rejected';
    service_id: string;
    provider_voice_id?: string;
    remote_deleted?: boolean;
    binding_state: 'not_applied' | 'ready' | 'stale' | 'removed';
  };
  status: JobStatus;
  progress: number;
  progress_detail?: string | null;
  waiting_for_job?: {
    id: string;
    kind: string;
    progress_detail?: string | null;
  } | null;
  error_code?: string | null;
  error_message?: string | null;
  attempts?: number;
  max_attempts?: number;
  available_at?: string | null;
  created_at: string;
  started_at?: string | null;
  finished_at?: string | null;
  updated_at?: string;
};

export type AudioPreviewPreparation = {
  status: 'ready' | 'queued' | 'running';
  artifact_id?: string;
  content_url?: string;
  mime_type?: string | null;
  job_id?: string;
};

export type GpuDevice = {
  name: string;
  vendor: string;
  memory_bytes?: number | null;
  vram_mb?: number | null;
  /** Shares the computer's memory; null when it cannot be told. */
  integrated?: boolean | null;
  apis?: string[];
};

export type RuntimeCapabilities = {
  /** What an engine calls a language that others name differently. */
  stt_language_aliases?: Record<string, Record<string, string>>;
  ffmpeg?: {
    available?: boolean;
    burn_video_encoders?: {
      id: string;
      label: string;
      hardware: boolean;
      codec: string;
    }[];
  };
  stt?: {
    crispasr?: boolean;
    audio_cpp_tools?: {
      runtime?: {
        available?: boolean;
      };
    };
    compute_backends?: string[];
    default_engine?: string;
    default_model_quantization?: string;
    models?: Record<
      string,
      {
        default?: boolean;
        installed?: boolean;
        precision?: string;
        supported_languages?: string[] | null;
        timed_supported_languages?: string[];
        language_support?: LanguageSupport;
        [key: string]: unknown;
      }
    >;
  };
  gpu?: {
    available?: boolean;
    devices?: GpuDevice[];
    guidance?: string;
  };
  processor_threads?: number | null;
  memory_bytes?: number | null;
  recording?: {
    browser_media_recorder?: boolean;
  };
  services?: Record<string, boolean>;
  [key: string]: unknown;
};

export type AuthStatus = {
  public_links?: { configured: boolean; enabled: boolean; revision: number };
  project_link?: {
    id: string;
    project_id: string;
    root_session_id: string;
    label: string;
    mode: 'manage_project' | 'review_translation';
  } | null;
  instance_id?: string;
  installation?: {
    mode: 'solo' | 'collaboration';
    revision: number;
    collaboration_enabled: boolean;
  };
  authenticated: boolean;
  initialized: boolean;
  csrf_token?: string | null;
  principal?: {
    subject: string;
    kind: string;
    scopes: string[];
    client_id: string | null;
    user_id: string | null;
    auth_revision: number | null;
    display_name: string | null;
    login_name: string | null;
    role: 'administrator' | 'user' | null;
  } | null;
  remote_access?: boolean;
  security_warning?: string;
  /** Signed in here with an account that has a password. */
  can_change_password?: boolean;
};

export type EventSnapshot = {
  cursor: number;
  /** Where the event stream goes on, for job events and changes alike. */
  event_cursor: string;
  retained_after: number;
  sessions: ItemPage<SessionRecord>;
  jobs: ItemPage<JobRecord>;
  capabilities: RuntimeCapabilities;
};

type OutcomePlanValue = {
  workflow_kind?: SessionRecord['workflow_kind'];
  focus?: string;
  transformations?: Record<string, boolean>;
  deliverables?: Record<string, boolean>;
  inputs: Record<string, string>;
  export?: Record<string, unknown>;
  [key: string]: unknown;
};

export type OutcomePlan = {
  revision: number;
  value: OutcomePlanValue;
  pipeline: {
    key?: string;
    title: string;
    [key: string]: unknown;
  }[];
  [key: string]: unknown;
};

type WorkflowUsage = {
  input_tokens: number;
  cached_input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  cost_usd: number | null;
  model_id: string;
  model_ids?: string[];
  event_count?: number;
  estimated?: boolean;
  has_unpriced_usage?: boolean;
  created_at: string | null;
};

type WorkflowRunMetrics = {
  started_at: string | null;
  finished_at: string | null;
  duration_seconds: number | null;
};

export type ArtifactRecord = {
  id: string;
  session_id?: string | null;
  kind: string;
  role: string;
  raw_role?: string;
  path?: string;
  relative_path: string;
  mime_type: string | null;
  size_bytes: number;
  content_hash: string;
  state: string;
  metadata_json?: Record<string, unknown>;
  created_at: string;
};

export type SourceAsset = {
  id: string;
  workspace_id?: string;
  artifact_id: string;
  display_name: string;
  kind: string;
  mime_type: string | null;
  external_path?: string | null;
  path?: string | null;
  size_bytes: number;
  content_hash: string;
  state: string;
  metadata?: Record<string, unknown>;
  revision: number;
  reference_count: number;
  current_reference_count: number;
  /** When a source in the trash is deleted by itself. */
  purge_after?: string | null;
  created_at: string;
  updated_at: string;
};

export type SessionSource = SourceAsset & {
  attachment: {
    id: string;
    role: string;
    is_current: boolean;
    revision: number;
  };
};

type SourceReference = {
  attachment_id: string;
  session_id: string;
  session_name: string;
  workflow_kind: SessionRecord['workflow_kind'];
  source_language: string;
  target_language: string | null;
  status: string;
  role: string;
  is_current: boolean;
  updated_at: string;
};

export type SourceReferencesPage = {
  items: SourceReference[];
  total: number;
  offset: number;
  next_offset: number | null;
};

export type ArtifactCandidate = {
  id: string;
  session_id: string | null;
  session_name: string | null;
  display_name: string;
  role: string;
  kind: string;
  mime_type: string | null;
  size_bytes: number;
  state: string;
  created_at: string;
  segment_ordinal?: number;
  segment_text?: string;
  speaker?: string | null;
};

/** With a project asked for, how many files it has beside its single recordings. */
export type ArtifactPage = ItemPage<ArtifactRecord> & {
  total?: number;
  single_recordings?: number;
};

export type ArtifactCandidatesPage = {
  items: ArtifactCandidate[];
  total: number;
  offset: number;
  next_offset: number | null;
};

type DocumentRevisionRecord = {
  id: string;
  revision_number: number;
  parent_revision_id?: string | null;
  reviewed: boolean;
  content_hash: string;
  created_at: string;
  segment_count: number;
  duration_ms: number;
  artifact: ArtifactRecord | null;
};

export type DocumentRecord = {
  id: string;
  stage: string;
  language?: string | null;
  active_revision_id?: string | null;
  created_at: string;
  revisions: DocumentRevisionRecord[];
};

export type AgentRun = {
  id: string;
  kind?: string;
  session_id?: string;
  source_artifact_id?: string;
  result_artifact_id?: string | null;
  job_id?: string | null;
  status: string;
  settings_json?: Record<string, unknown>;
  error_message?: string | null;
  created_at?: string;
  updated_at?: string;
};

export type AgentStep = {
  id: string;
  agent_run_id: string;
  ordinal: number;
  phase: string;
  status: string;
  summary?: string | null;
  input_json?: Record<string, unknown>;
  output_json?: Record<string, unknown>;
  cost_usd?: number | null;
  created_at?: string;
};

export type JobPage = ItemPage<JobRecord> & {
  next_cursor?: string | null;
  counts?: { running: number; queued: number };
};

export type JobLogPage = ItemPage<JobLogRecord> & { truncated?: boolean };

export type JobLogRecord = {
  id: number;
  event_type: string;
  payload_json: Record<string, unknown>;
  created_at: string;
};

export type WaveformData = {
  /** Set while it is being made. */
  job_id?: string | null;
  points?: number[];
  peaks?: number[];
  min?: number[];
  max?: number[];
  duration_ms?: number;
  start_ms?: number;
  end_ms?: number;
  [key: string]: unknown;
};

export type ArtifactContext = {
  artifact?: ArtifactRecord;
  parents?: ArtifactRecord[];
  children?: ArtifactRecord[];
  usage?: UsageSummary | null;
  [key: string]: unknown;
};

export type SubtitleSegment = {
  /** Browser-only identity for an unsaved split or merge; never sent to the API. */
  draft_id?: string;
  id?: string;
  turn_id?: string | null;
  starts_new_turn?: boolean;
  source_passage_ids?: string[];
  /** Browser-only: the saved rows that a split or joined one was made from. */
  origin_ids?: string[];
  ordinal: number;
  start_ms: number;
  end_ms: number;
  text: string;
  speaker?: string | null;
  review_state?: 'clear' | 'uncertain';
  review_note?: string;
  evidence_ids?: string[];
  uncertain_source_cue_ids?: number[];
  edit_capabilities?: {
    ownership: 'exact' | 'fragment' | 'combined' | 'unverified';
    text: boolean;
    display_timing: boolean;
    speaker: boolean;
    start_new_utterance: boolean;
    split: boolean;
    merge: boolean;
    delete: boolean;
    reason: string;
  };
  owned_passages?: SpokenPassage[];
};

export type SpokenPassage = {
  id: string;
  starts_new_turn?: boolean;
  deleted?: boolean;
  text: string;
  speaker?: string;
  start_ms: number;
  end_ms: number;
  turn_id?: string | null;
  review_state?: string;
  review_note?: string;
};

export type SubtitleEvidenceRoute =
  | 'whisper'
  | 'parakeet'
  | 'moss'
  | 'qwen3'
  | 'azure_mai_transcribe_1_5'
  | 'azure_mai_transcribe_2'
  | 'azure_mai_transcribe_2_5'
  | 'audio_llm';

export type SubtitleEvidenceRouteOption = {
  route: SubtitleEvidenceRoute;
  label: string;
  local: boolean | null;
  remote: boolean | null;
  timing_method: string;
  ready: boolean | null;
  language_supported: boolean | null;
  reason: string;
};

export type SubtitleSplitInspection = {
  status: 'available' | 'unavailable';
  reason: string | null;
  next_offset: number | null;
  source_window?: { start_ms: number; end_ms: number };
  boundaries: Array<{
    id: string;
    after_word: number;
    text_offset_utf16?: number;
    left_end_ms: number;
    right_start_ms: number;
    left_text?: string;
    right_text?: string;
  }>;
};

type SubtitleEvidenceWord = {
  text: string;
  start_ms: number;
  end_ms: number;
  speaker?: string | null;
  confidence?: number | null;
};

type SubtitleEvidenceSegment = {
  text: string;
  start_ms: number;
  end_ms: number;
  speaker?: string | null;
  words?: SubtitleEvidenceWord[];
};

export type SubtitleEvidenceCandidate = {
  id: string;
  route: SubtitleEvidenceRoute;
  status: 'success' | 'failed';
  text?: string;
  context_text?: string;
  selection_method?: 'word_overlap' | 'segment_overlap' | 'bounded_clip';
  language?: string;
  timing_kind?: string;
  provider?: string;
  model?: string;
  engine?: string;
  compute_backend?: string;
  segments?: SubtitleEvidenceSegment[];
  words?: SubtitleEvidenceWord[];
  transcript_artifact_id?: string | null;
  transport?: {
    input_contract?: string;
    provider_wire_mapping?: string;
    audio_consumption?: 'confirmed' | 'unreported';
    [key: string]: unknown;
  };
  usage?: Record<string, unknown>;
  cost?: {
    kind?: 'actual' | 'estimate' | 'not_applicable' | 'unknown';
    amount?: number | null;
    currency?: string;
    unit?: string;
    usd?: number | null;
    source?: string;
    [key: string]: unknown;
  };
  error?: string;
};

export type SubtitleEvidenceRecord = {
  id: string;
  revision?: string;
  evidence_id?: string;
  session_id: string;
  source_artifact_id: string;
  source_media_artifact_id?: string | null;
  source_revision_id: string;
  source_segment_id?: string | null;
  cue_id: number;
  start_ms: number;
  end_ms: number;
  clip_start_ms: number;
  clip_end_ms: number;
  reason: string;
  routes?: SubtitleEvidenceRoute[];
  routes_json?: SubtitleEvidenceRoute[];
  audio_model_ids?: string[];
  status:
    | 'queued'
    | 'running'
    | 'completed'
    | 'failed'
    | 'resolved'
    | 'uncertain'
    | 'dismissed';
  job_id?: string | null;
  job_status?: string | null;
  clip_artifact_id?: string | null;
  candidates?: SubtitleEvidenceCandidate[];
  candidates_json?: SubtitleEvidenceCandidate[];
  resolution?: Record<string, unknown>;
  resolution_json?: Record<string, unknown>;
  error_message?: string | null;
  created_at: string;
  updated_at: string;
};

export type SubtitleAttribution = {
  actor: {
    user_id: string;
    via: 'browser' | 'token' | 'link';
    token_id: string | null;
  };
  on_behalf_of: {
    system: string;
    subject: string;
    name: string;
    written_as: 'person' | 'model';
    accepted_by: { subject: string; name: string } | null;
    worker: string | null;
  } | null;
  note: string;
};

export type SubtitleReviewColumn = {
  artifact_id: string;
  source_content_hash?: string;
  source_media_artifact_id?: string | null;
  source_media_mime_type?: string | null;
  source_media_kind?: string | null;
  source_media_error?: string | null;
  role: string;
  stage: string;
  document_id: string;
  revision_id: string;
  active_revision_id?: string | null;
  revision: number;
  reviewed: boolean;
  attribution?: SubtitleAttribution | null;
  language?: string | null;
  segments: SubtitleSegment[];
  logical_passages?: SpokenPassage[];
  composition_hash?: string;
  composition_settings?: Record<string, unknown>;
  limits?: CaptionLimits;
  /** An export keeps these rows, line breaks and times as they stand. */
  captions_exact?: boolean;
};

/** What an export holds the captions of one version to. */
export type CaptionLimits = {
  max_chars_per_second: number;
  max_chars_per_line: number;
  max_lines: number;
  min_duration_ms: number;
  /** Full-width characters count as one, others as half. */
  wide_characters: boolean;
};

export type SubtitleComparisonRow = {
  start_ms: number;
  end_ms: number;
  changed: boolean;
  cells: Record<string, SubtitleSegment[]>;
};

export type SubtitleReviewCatalogItem = {
  artifact_id: string;
  role: string;
  stage: string;
  version: number;
  document_id: string;
  revision_id: string;
  revision: number;
  reviewed: boolean;
  attribution?: SubtitleAttribution | null;
  language?: string | null;
  segment_count: number;
  /** For a translation: the version it was made from, if it is still there. */
  source_artifact_id?: string | null;
  state: string;
  created_at: string;
};

export type SubtitleReviewCatalog = {
  session_id: string;
  items: SubtitleReviewCatalogItem[];
};

export type SubtitleReviewPayload = {
  edit_mode?: 'display' | 'passages';
  session_id: string;
  primary_artifact_id: string;
  columns: SubtitleReviewColumn[];
  rows: SubtitleComparisonRow[];
};

type WorkflowStageArtifact = ArtifactRecord & {
  version: number;
  created_at: string;
  is_selected: boolean;
  parent_ids: string[];
  settings_hash?: string | null;
};

export type WorkflowStage = {
  number: number;
  key: string;
  title: string;
  explanation: string;
  status:
    'unavailable' | 'ready' | 'running' | 'completed' | 'stale' | 'failed';
  executable: boolean;
  toggle?: boolean;
  toggle_only?: boolean;
  enabled?: boolean | null;
  optimization_timing?: 'document' | 'generation';
  included: boolean;
  required?: boolean;
  artifact?: WorkflowStageArtifact | null;
  artifacts?: WorkflowStageArtifact[];
  selected_artifact_id?: string | null;
  selection_revision?: number;
  artifact_history_total?: number;
  artifact_history_has_more?: boolean;
  artifact_history_next_before_version?: number | null;
  job_id?: string | null;
  agent_run_id?: string | null;
  resumable?: boolean;
  progress?: number | null;
  progress_basis?: 'job' | 'segments';
  /** Cancelling was asked for; the work ends at its next safe point. */
  canceling?: boolean;
  detail?: string | null;
  usage?: WorkflowUsage | null;
  run_metrics?: WorkflowRunMetrics | null;
  resolved_input?: {
    artifact_id: string;
    role: string;
    stage_key?: string | null;
    version?: number | null;
    label: string;
    origin?: string | null;
    selection_stage?: string | null;
    selected_artifact_id?: string | null;
  } | null;
};

/**
 * The answer to choosing a version of a stage. Earlier stages follow to the version
 * it was made from, and later ones that were made from another one are cleared.
 */
export type StageSelectionReceipt = {
  stage_key: string;
  artifact_id: string | null;
  revision: number;
  restored?: Record<string, string>;
  cleared: string[] | boolean;
};

export type WorkflowSnapshot = {
  subtitle_source?: { subtitle_artifact_id?: string | null } | null;
  session_id: string;
  workflow_kind: string;
  workflow_preset: string;
  revision: number;
  stages: WorkflowStage[];
  sources: {
    id: string;
    filename: string;
    kind: string;
    role: string;
  }[];
};

export type SettingsPayload = {
  workspace_id?: string;
  revision: number;
  global_revision?: number;
  effective: Record<string, unknown>;
  override: Record<string, unknown>;
  global?: Record<string, unknown>;
  /** Where each value comes from: the project, the workspace, the book. */
  origins?: Record<string, string>;
  subtitle_profiles?: Record<string, SubtitleLanguageProfile | null>;
  subtitle_automatic_profiles?: Record<string, SubtitleLanguageProfile | null>;
  context?: {
    source_profile?: string;
    has_source_audio?: boolean;
    has_source_video?: boolean;
    applicable_groups?: string[];
    [key: string]: unknown;
  };
  [key: string]: unknown;
};

export type SubtitleLanguageProfile = {
  language: string;
  limits: Record<string, { effective: number }>;
};

export type GlobalDefaultsPayload = {
  workspace_id?: string;
  can_manage?: boolean;
  setting_scope?: 'workspace' | 'installation';
  revision: number;
  value: Record<string, unknown>;
  builtin?: Record<string, unknown>;
  effective?: Record<string, unknown>;
  [key: string]: unknown;
};

export type VoiceProviderRegistration = {
  status?: string;
  voice_id?: string;
  sample_id?: string;
  managed_by?: string;
  protocol?: string;
  resource_kind?: string;
  endpoint_fingerprint?: string;
  stale_reason?: string;
  [key: string]: unknown;
};

export type VoiceRecord = {
  id: string;
  name: string;
  language?: string;
  description?: string | null;
  metadata_json?: {
    providers?: Record<string, VoiceProviderRegistration>;
    [key: string]: unknown;
  };
  revision: number;
  bundled?: boolean;
  sample_count?: number;
  available_sample_count?: number;
  preferred_sample_id?: string | null;
  preferred_sample_transcript_reviewed?: boolean;
  preferred_sample_duration_seconds?: number | null;
  /** The longest sample a service takes, by the service's id. */
  sample_seconds_limits?: Record<string, number>;
};

export type GoogleVoiceDesignReceipt = {
  voice_id: string;
  workspace_id?: string;
  provider_voice_id?: string;
  service_id?: string;
  model?: string;
  voice_revision?: number;
  artifact_id?: string;
  warning?: string;
};

type TtsLanguage = {
  id?: string;
  name?: string;
  code?: string;
  [key: string]: unknown;
};

export type TtsRequestParameter = {
  type: 'integer' | 'number' | 'boolean' | 'string';
  default?: number | string | boolean | null;
  native_default?: number | string | boolean | null;
  default_source?: string;
  default_note?: string;
  description?: string;
  minimum?: number;
  maximum?: number;
  exclusive_minimum?: number;
  exclusive_maximum?: number;
  enum?: string[];
};

export type ProviderModelLifecycle = {
  provider_id: string;
  model_id: string;
  status: 'deprecated' | 'shut_down';
  reviewed_on: string;
  source_url: string;
  shutdown_date?: string | null;
  shutdown_is_earliest?: boolean;
  replacement_model_ids: string[];
  migration_kind: 'tts_model' | 'different_api';
};

type TtsModel = {
  model_lifecycle?: ProviderModelLifecycle;
  language_support?: LanguageSupport;
  catalogue_info?: AudioCppModelInfo;
  family?: string;
  reference_text?: string;
  supported_languages?: string[];
  request_parameters?: Record<string, TtsRequestParameter>;
  id: string;
  label?: string;
  display_name?: string;
  name?: string;
  license?: {
    url: string;
    name?: string;
    id?: string;
  };
  languages?: (string | TtsLanguage)[];
  [key: string]: unknown;
};

export type TtsCatalogueObservation = {
  source: 'configured' | 'runtime' | 'cache';
  scope: 'service';
  service_id: string;
  checked_at: string | null;
  complete: boolean;
  error: string | null;
};

export type TtsService = {
  catalogue?: TtsCatalogueObservation;
  catalogue_role?: 'primary' | 'compatibility' | 'external';
  replacement_service_id?: string | null;
  replacement_model_family?: string | null;
  id: string;
  name: string;
  description?: string;
  source_url?: string;
  kind?: string;
  provider?: string;
  adapter?: string;
  api_base?: string;
  connection_mode?: 'external' | 'managed_local';
  managed_service_id?: string;
  manager_available?: boolean;
  manager_component_id?: string;
  manager_component_state?: string;
  manager_supported_actions?: string[];
  manager_endpoint_read_only?: boolean;
  manager_service?: {
    id?: string;
    endpoint?: string | null;
    process?: { pid?: number } | null;
    health?: { state?: string; message?: string } | null;
  } | null;
  api_key_env?: string;
  secret_ref?: string;
  speech_path?: string;
  models_path?: string;
  voices_path?: string;
  request_fields?: unknown;
  request_defaults?: Record<string, unknown>;
  auth_mode?: string;
  vertex_project?: string;
  vertex_location?: string;
  /** Empty until the service has been asked. */
  online?: boolean | null;
  available?: boolean | null;
  availability_reason?: string | null;
  health_checked_at?: string | null;
  models?: string[];
  model_catalog?: TtsModel[];
  default_model?: string;
  voices?: string[];
  live_voices?: string[];
  voice_catalogues?: Record<string, string[]>;
  voice_metadata?: Record<string, Record<string, unknown>>;
  voice_catalogue_warning?: string;
  managed_google_voice_ids?: string[];
  default_voice?: string;
  default_voices?: Record<string, string>;
  default_voices_by_language?: Record<string, Record<string, string>>;
  generation_prompt_models?: string[];
  expressive_capabilities?: Record<string, SpeechCapabilities>;
  supports_voice_cloning?: boolean;
  supports_voice_deletion?: boolean;
  supports_dynamic_catalog?: boolean;
  supports_model_upload?: boolean;
  supports_prebuilt_voices?: boolean;
  voice_reference_text?: 'required' | 'optional' | 'ignored';
  model_voice_modes?: Record<
    string,
    'prebuilt' | 'cloning' | 'hybrid' | 'optional_cloning' | 'design'
  >;
  supports_batch_synthesis?: boolean;
  supports_parallel_synthesis?: boolean;
  batch_synthesis?: {
    supported?: boolean;
    streaming?: boolean;
    endpoint?: string;
    protocol?: string;
    default_batch_size?: number;
    max_batch_size?: number;
    parallelism?: number;
  };
  settings?: Record<string, unknown>;
  credential_required?: boolean;
  credential_configured?: boolean;
  credential_source?: string;
  credential_backend?: 'database' | 'environment' | 'keyring' | 'file';
  credential_reference?: string | null;
  clear_api_key?: boolean;
  delete_previous_credential?: boolean;
  api_key?: string;
  [key: string]: unknown;
};

type TtsPreviewRecord = {
  artifact_id: string;
  service_id: string;
  model: string;
  voice: string;
  language: string;
  preview_text?: string;
  updated_at?: string;
};

export type TtsSettingsValue = {
  provider_configs?: TtsService[];
  [key: string]: unknown;
};

export type TtsCatalogue = {
  workspace_id?: string;
  can_manage?: boolean;
  can_refresh?: boolean;
  services: TtsService[];
  profiles?: TtsService[];
  value?: TtsSettingsValue;
  revision?: number;
  default_value?: Record<string, unknown>;
  default_service?: string;
  default_revision?: number;
  builtin_defaults?: Record<string, unknown>;
  previews?: TtsPreviewRecord[];
  [key: string]: unknown;
};

export type TtsCompactCatalogue = {
  workspace_id?: string;
  can_manage?: boolean;
  can_refresh?: boolean;
  view: 'compact';
  revision?: number;
  default_service?: string;
  recommended_service?: string;
  default_revision?: number;
  manager?: Record<string, unknown>;
  services: TtsService[];
};

export type TtsServiceDetailResponse = {
  workspace_id?: string;
  can_manage?: boolean;
  can_refresh?: boolean;
  view: 'detail';
  revision?: number;
  default_service?: string;
  recommended_service?: string;
  default_revision?: number;
  selected_models?: string[];
  service: TtsService;
};

export type TtsDiscovery = Partial<TtsService> & {
  success?: boolean;
  languages?: string[];
  message?: string;
  confidence?: string;
  /** It lists models or voices, but how it is asked for speech is a guess. */
  route_assumed?: boolean;
  error?: string;
};

export type SttService = {
  id: string;
  name: string;
  description?: string;
  adapter?: string;
  api_base?: string;
  transcription_path?: string;
  model?: string;
  models?: string[];
  api_key_env?: string;
  secret_ref?: string;
  source_url?: string;
  word_timestamps?: boolean | 'conditional' | 'unverified';
  diarization?: boolean;
  languages?: string[];
  settings?: Record<string, unknown>;
  credential_required?: boolean;
  credential_configured?: boolean;
  credential_source?: string;
  credential_backend?: 'database' | 'environment' | 'keyring' | 'file';
  credential_reference?: string | null;
  clear_api_key?: boolean;
  delete_previous_credential?: boolean;
  api_key?: string;
  [key: string]: unknown;
};

export type SttSettingsValue = {
  provider_configs?: SttService[];
  [key: string]: unknown;
};

export type SttCatalogue = {
  workspace_id?: string;
  can_manage?: boolean;
  can_refresh?: boolean;
  services: SttService[];
  profiles: SttService[];
  value: SttSettingsValue;
  revision: number;
  default_service?: string;
};

export type XttsModelUpload = {
  id: string;
  object: string;
  owned_by: string;
  bytes: number;
  is_default?: boolean;
  is_local?: boolean;
  removable?: boolean;
  source?: string;
  relative_path?: string | null;
  bundle_complete?: boolean;
};

export type XttsModel = {
  id: string;
  object: string;
  created?: number;
  owned_by: string;
  is_default: boolean;
  is_local: boolean;
  removable: boolean;
  source: string;
  relative_path: string | null;
  bundle_complete: boolean;
  lifecycle_supported: boolean;
};

export type XttsModelCatalogue = {
  object: string;
  data: XttsModel[];
  lifecycle_supported: boolean;
  compatibility: string | null;
  wrapper?: { version?: string; status?: string } | null;
};

export type XttsModelDeletion = {
  id: string;
  object: string;
  deleted: boolean;
  evicted: boolean;
};

export type ProviderRecord = {
  id: string;
  kind?: string;
  provider_key: string;
  label: string;
  enabled: boolean;
  base_url?: string | null;
  options_json?: Record<string, unknown>;
  revision?: number;
  [key: string]: unknown;
};

export type ProviderModelRecord = {
  id: string;
  provider_id: string;
  model_id: string;
  is_active?: boolean;
  is_default?: boolean;
  input_modalities?: Array<'text' | 'image' | 'audio' | 'video' | 'pdf'>;
  output_modalities?: Array<'text' | 'image' | 'audio'>;
  supports_audio_input?: boolean;
  [key: string]: unknown;
};

export type StageAudioImpact =
  | {
      available: true;
      blocks_with_audio: number;
      /** At most this many of them would be written again and need new audio. */
      blocks_losing_audio: number;
      /** This many of those keep their words and may keep their recording. */
      blocks_same_words: number;
    }
  | { available: false; reason: string };

export type StageRerunImpact = {
  audio_impact?: StageAudioImpact;
  dependent_selections?: {
    role: string;
    [key: string]: unknown;
  }[];
  descendant_total?: number;
  descendants?: {
    stage?: string;
    [key: string]: unknown;
  }[];
  [key: string]: unknown;
};

export type StageSettingsMismatch = {
  mismatches: {
    stage: string;
    changed_fields: string[];
    reasons?: string[];
    stored?: Record<string, unknown> | null;
    current?: Record<string, unknown> | null;
  }[];
  [key: string]: unknown;
};

export type StageArtifactPage = {
  items: WorkflowStageArtifact[];
  total: number;
  has_more: boolean;
  next_before_version: number | null;
  revision?: number;
  selected_artifact_id?: string | null;
  [key: string]: unknown;
};

type SpeechPlanDecision = {
  span_id?: string;
  action?: string;
  confidence?: string | number;
  [key: string]: unknown;
};

type SpeechPlanCandidate = {
  id: string;
  text: string;
  task?: string;
  signals?: string[];
  [key: string]: unknown;
};

type SpeechPlanDiscovery = {
  source_text?: string;
  [key: string]: unknown;
};

export type SpeechPlan = {
  version?: number;
  status?: string;
  mode_used?: string;
  model?: string;
  language?: string;
  voice_language?: string;
  decisions?: SpeechPlanDecision[];
  candidates?: SpeechPlanCandidate[];
  discoveries?: SpeechPlanDiscovery[];
  known_pronunciations?: { text: string; spoken: string }[];
  proposals?: { source_form: string; phonetic: string }[];
  validation?: {
    errors?: string[];
    warnings?: string[];
  };
  [key: string]: unknown;
};

type AudioVerification = {
  status?: string;
  metrics?: {
    rms_dbfs?: number;
    peak_dbfs?: number;
    tail_rms_dbfs?: number;
    [key: string]: unknown;
  };
  issues?: {
    code?: string;
    message?: string;
    [key: string]: unknown;
  }[];
  [key: string]: unknown;
};

export type AudioTake = {
  id: string;
  generation_task_run_id?: string | null;
  generation_run_id?: string | null;
  artifact_id?: string | null;
  parent_take_id?: string | null;
  kind?: string;
  status: string;
  duration_ms?: number | null;
  is_active: boolean;
  revision: number;
  created_at?: string;
  source_text?: string | null;
  synthesized_text?: string | null;
  llm_optimized?: boolean;
  llm_model?: string | null;
  audio_verification?: AudioVerification | null;
  rendered_voices?: {
    voice: string | null;
    speaker_ids: string[];
    speaker_labels?: string[];
    source: string | null;
  }[];
  assembly_silences?: { at_ms: number; duration_ms: number }[];
  is_reused?: boolean;
  /** Whether it says the words the passage has now. */
  is_current?: boolean;
};

type SpeechBlockSourceCue = {
  reference: string | number;
  start_ms?: number | null;
  end_ms?: number | null;
  display_text?: string;
  speech_text?: string;
  display_spans?: [number, number][];
  speech_spans?: [number, number][];
};

export type SpeechBlockDecision = {
  action?: string;
  reason_code?: string;
  summary?: string;
  measurements?: Record<string, string | number | boolean | null>;
  source_references?: (string | number)[];
  [key: string]: unknown;
};

type SpeechBlockProvenance = {
  schema_version?: string | number;
  origin?: string;
  source_reference_namespace?: string;
  source_cues?: SpeechBlockSourceCue[];
  formation_events?: SpeechBlockDecision[];
  boundary_before?: SpeechBlockDecision | null;
  risk_flags?: string[];
  [key: string]: unknown;
};

export type GenerationSegment = {
  take_count?: number;
  take_history_loaded?: boolean;
  history_take_id?: string | null;
  passage_structure?: PassageStructure;
  search_matches?: { start: number; end: number }[];
  audio_reuse_reason?: string;
  has_reusable_take?: boolean;
  id: string;
  plan_revision_id?: string | null;
  previous_segment_id?: string | null;
  ordinal: number;
  node_kind: 'paragraph' | 'heading' | 'chapter_marker' | 'subtitle_cue';
  /** Why it stays a passage of its own; null where it can be merged. */
  merge_blocked_reason?: string | null;
  paragraph_break_after: boolean;
  speaker?: string | null;
  text: string;
  source_segment_ids?: (string | number)[];
  alignment_group?: string | null;
  speech_block_provenance?: SpeechBlockProvenance | null;
  optimized_text?: string | null;
  speech_plan?: SpeechPlan;
  speech_annotation_xml?: string | null;
  speech_annotation?: {
    decision: 'none' | 'steer';
    delivery: Record<string, unknown>;
    spans: Array<{
      anchor: { quote: string; occurrence?: number | null };
      delivery: Record<string, unknown>;
    }>;
    events: Array<{
      kind: string;
      anchor?: { quote: string; occurrence?: number | null } | null;
      position: 'before' | 'after';
      duration_ms?: number | null;
    }>;
  };
  optimization_status?: string | null;
  optimization_reviewed?: boolean;
  optimization_model?: string | null;
  voice_id?: string | null;
  voice?: string | null;
  retained_voice?: {
    binding: {
      voice_id?: string | null;
      voice?: string | null;
      voice_description?: string | null;
      service?: string | null;
      model?: string | null;
    };
    display_name: string;
    adapter: string;
    model: string;
  };
  language?: string | null;
  silence_after_ms?: number;
  assembly_silence_after_ms?: number;
  marked: boolean;
  removed: boolean;
  status: string;
  /** Why the last attempt gave no recording, in the words of the service. */
  failure?: {
    message: string;
    kind?: string | null;
    run_id?: string | null;
    /** A new recording failed, and the passage kept the one before. */
    kept_previous?: boolean;
  } | null;
  revision: number;
  takes: AudioTake[];
};

export type GenerationSegmentPage = {
  active_plan_revision_id?: string | null;
  is_active_revision?: boolean;
  boundary_flag_count?: number;
  items: GenerationSegment[];
  next_cursor: number | null;
  total: number;
  plan_revision_id: string | null;
  plan_revision_number?: number | null;
  parent_revision_id?: string | null;
  operation_json?: Record<string, unknown> | null;
  /** Top-level operation_json keys left out of a summary page (values over 4 KB). */
  operation_json_omitted?: string[];
  speech_block_settings?: Record<string, unknown> | null;
};

export type SpeechBlockTopologyResult = {
  plan_revision_id: string;
  parent_revision_id?: string | null;
  revision_number: number;
  operation_json?: Record<string, unknown>;
  segment_ids: string[];
  affected_segment_ids?: string[];
};

export type OutputAssembly = {
  id: string;
  session_id: string;
  generation_run_id?: string | null;
  audio_version_side?: 'before' | 'after' | null;
  job_id?: string | null;
  artifact_id?: string | null;
  status: string;
  progress: number;
  progress_detail?: string | null;
  settings_hash?: string | null;
  error_message?: string | null;
  created_at?: string;
  updated_at?: string;
};

export type ExportAudioVersion = {
  assembly_id: string | null;
  artifact_id: string;
  generation_run_id: string | null;
  run_sequence_number: number | null;
  /** The run's status; `run_exportable` says whether an export may name it. */
  run_status?: string | null;
  run_exportable?: boolean | null;
  /** Which side of a recast run this assembly was made from. */
  audio_version_side?: 'before' | 'after' | null;
  plan_revision_id: string | null;
  plan_revision_number: number | null;
  active_revision: boolean;
  assembled_at: string;
};

export type ExportAudioDescription = {
  status: 'named' | 'ambiguous' | 'none';
  version: ExportAudioVersion | null;
  candidates: ExportAudioVersion[];
  /** Passages of the active speech plan, and how many have no recording chosen. */
  current_recordings?: { passages: number; without_recording: number };
};

export type UsageSummary = {
  total_cost_usd?: number | null;
  commercial?: boolean;
  estimated?: boolean;
  has_unpriced_usage?: boolean;
  input_tokens?: number;
  cached_input_tokens?: number;
  output_tokens?: number;
  total_tokens?: number;
  model_ids?: string[];
  stages?: Array<{
    stage: string;
    cost_usd: number;
    event_count: number;
    priced_event_count: number;
    input_tokens: number;
    cached_input_tokens: number;
    output_tokens: number;
  }>;
  [key: string]: unknown;
};

export type GenerationRun = {
  audio_version_assemblies?: Partial<
    Record<'before' | 'after', OutputAssembly>
  >;
  audio_version?: {
    kind: 'recast';
    selectors: { key: string; label: string }[];
    target_count: number;
    generated_count: number;
    applied_count: number;
    remaining_count: number;
    before_available: boolean;
    undone: boolean;
  };
  queued_segment_ids?: string[];
  waiting_for_job?: {
    id: string;
    kind: string;
    progress_detail?: string | null;
  } | null;
  id: string;
  session_id: string;
  plan_revision_id: string;
  source_generation_run_id?: string | null;
  output_generation_run_id?: string | null;
  early_repair_parent_run_id?: string | null;
  phase?: string;
  second_pass?: string | null;
  /** Why the second pass the run's settings ask for does not run. */
  second_pass_skipped?: 'repair' | 'regroup' | null;
  second_pass_skip_reason?: string | null;
  completes_generation_run_id?: string | null;
  timing_repair?: {
    result_generation_run_id: string;
    result_plan_revision_id: string;
    result_sequence_number: number;
    applied_count: number;
    attempt_count: number;
    checked_count?: number | null;
    candidate_count?: number | null;
    attempted_count?: number | null;
    pass_completed?: boolean | null;
    /** A pass that accepted a repair and stopped can be continued. */
    continuable?: boolean | null;
    no_effect?: boolean | null;
    effect?: {
      /** Absent unless the pass placed every block. */
      remaining_late_cues?: number;
      remaining_worst_lag_ms?: number;
    } | null;
    usage?: UsageSummary;
    status:
      | 'running'
      | 'completed'
      | 'partial'
      | 'failed'
      | 'stopped'
      | 'skipped'
      | 'no_effect'
      | 'rejected';
    kind?: string | null;
    reason?: string | null;
    no_eligible_groups?: boolean | null;
    repair_rejection_reasons?: Record<string, number>;
    versions: {
      generation_run_id: string;
      plan_revision_id: string;
      sequence_number: number;
      status: string;
      repair_status: string;
      repair_reason?: string | null;
      reason?: string | null;
      member_count?: number | null;
      source_block_ordinal?: number | null;
      /** The recordings of an attempt that was not accepted go after a while. */
      audio_cleared?: boolean;
      created_at?: string;
    }[];
  };
  resume_source_on_completion?: boolean;
  sequence_number: number;
  operation: string;
  label: string;
  job_id?: string | null;
  status: string;
  progress: number;
  progress_detail?: string | null;
  pause_requested?: boolean;
  cancel_requested?: boolean;
  /** Passages without a recording because every attempt failed. */
  failed_count?: number;
  /** The first fifty of them, in the order of the book. */
  failed_segment_ids?: string[];
  /** Passages whose new recording failed, so that they keep the one before. */
  kept_previous_count?: number;
  kept_previous_segment_ids?: string[];
  /** Their places in the book, counted from 0. */
  kept_previous_ordinals?: number[];
  settings_hash?: string;
  /** Only on a run that was read in full. */
  settings_snapshot?: Record<string, unknown>;
  /** What a compact run says about its speech instead. */
  speech_settings?: { service?: string; model?: string; voice?: string };
  error_message?: string | null;
  take_count?: number;
  usage?: UsageSummary;
  assembly?: OutputAssembly | null;
  created_at?: string;
  updated_at?: string;
};

export type RvcModelCatalogue = {
  available: boolean;
  items: string[];
};
