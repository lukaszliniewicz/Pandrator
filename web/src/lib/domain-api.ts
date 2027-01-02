import {
  ApiMutationAttempt,
  ApiError,
  apiJson,
  uploadXttsModelBundle,
  typedApiJson,
  type ApiSchema,
  type UploadProgressCallback,
  type UploadTransferCompleteCallback
} from './api';
import {
  fetchTtsCatalogue,
  fetchTtsServiceDetail,
  speechScopeQuery,
  type SpeechCatalogueScope
} from './speech-catalogue-api';
import type { GenerationControls } from './generation-controls';
import type { LeftOutPage, LeftOutRestored } from './left-out';
import {
  admitGeneration,
  type AdmissionProgress
} from './generation-admission';
import type {
  AgentRun,
  AgentStep,
  ArtifactContext,
  ArtifactRecord,
  AudioPreviewPreparation,
  AuthStatus,
  BranchHold,
  DocumentRecord,
  EventSnapshot,
  ExportAudioDescription,
  ForkedSessionRecord,
  TranslationProjectPayload,
  ProjectOperation,
  ProjectExportManifest,
  ProjectExportBundle,
  GenerationRun,
  GenerationSummary,
  GenerationSegment,
  GenerationSegmentPage,
  SpeechBlockTopologyResult,
  GlobalDefaultsPayload,
  ItemPage,
  JobRecord,
  JobLogPage,
  JobPage,
  MediaEditDispatchRun,
  MediaEditRange,
  MediaEditState,
  OutcomePlan,
  OutputAssembly,
  ProviderModelRecord,
  ProviderRecord,
  RuntimeCapabilities,
  RvcModelCatalogue,
  SessionRecord,
  SessionSource,
  SettingsPayload,
  SourceAsset,
  SourceReferencesPage,
  ArtifactCandidatesPage,
  ArtifactPage,
  StageArtifactPage,
  StageRerunImpact,
  StageSettingsMismatch,
  SubtitleReviewPayload,
  SubtitleReviewCatalog,
  SubtitleEvidenceRecord,
  SubtitleEvidenceRoute,
  SubtitleEvidenceRouteOption,
  SubtitleSplitInspection,
  TtsCompactCatalogue,
  XttsModelCatalogue,
  XttsModelDeletion,
  StageSelectionReceipt,
  XttsModelUpload,
  VoiceRecord,
  WaveformData,
  WorkflowSnapshot
} from './api-models';

/** The version that a save of subtitles made. */
type SavedSubtitleRevision = {
  artifact_id: string;
  document_id: string;
  revision_id: string;
  revision: number;
};

export const mediaEditApi = {
  state: (sessionId: string, signal?: AbortSignal) =>
    apiJson<MediaEditState>(`/sessions/${sessionId}/media-edit`, { signal }),
  prepare: (sessionId: string, force = false, keepCuts = true) =>
    apiJson<MediaEditState>(`/sessions/${sessionId}/media-edit/prepare`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        force,
        // Said whenever a plan is made anew: a server from before this field
        // would drop the cuts, and refuses the request instead.
        ...(force ? { keep_cuts: keepCuts } : {})
      })
    }),
  update: (
    sessionId: string,
    revision: number,
    body: {
      keep_ranges: MediaEditRange[];
      instructions?: string;
      reviewed?: boolean;
    }
  ) =>
    apiJson<MediaEditState>(`/sessions/${sessionId}/media-edit`, {
      method: 'PUT',
      headers: {
        'Content-Type': 'application/json',
        'If-Match': `"${revision}"`
      },
      body: JSON.stringify(body)
    }),
  propose: (
    sessionId: string,
    revision: number,
    instructions: string,
    model?: string
  ) =>
    apiJson<JobRecord>(`/sessions/${sessionId}/media-edit/propose`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        revision,
        instructions,
        ...(model ? { model } : {})
      })
    }),
  dispatchRuns: (sessionId: string, limit = 20) =>
    apiJson<ItemPage<MediaEditDispatchRun>>(
      `/sessions/${sessionId}/media-edit-dispatch-runs?limit=${limit}`
    ),
  dispatchRun: (runId: string, signal?: AbortSignal) =>
    apiJson<MediaEditDispatchRun>(`/media-edit-dispatch-runs/${runId}`, {
      signal
    }),
  cancelDispatch: (runId: string) =>
    apiJson<MediaEditDispatchRun>(
      `/media-edit-dispatch-runs/${runId}/terminate`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}'
      }
    ),
  createDispatch: (sessionId: string, revision: number, instructions: string) =>
    apiJson<MediaEditDispatchRun>(
      `/sessions/${sessionId}/media-edit-dispatch-runs`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ revision, instructions })
      }
    ),
  render: (sessionId: string, revision: number) =>
    apiJson<JobRecord>(`/sessions/${sessionId}/media-edit/render`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ revision })
    })
};

type SubtitleEvidenceProjection = {
  record: SubtitleEvidenceRecord;
  job?: JobRecord | null;
};

function flattenSubtitleEvidence(
  projection: SubtitleEvidenceProjection
): SubtitleEvidenceRecord {
  return {
    ...projection.record,
    job_status: projection.job?.status ?? projection.record.job_status
  };
}

export const appApi = {
  authStatus: () =>
    typedApiJson<'/api/v1/auth/status', 'get', AuthStatus>(
      '/api/v1/auth/status',
      'get'
    ),
  login: (password: string, loginName?: string) =>
    typedApiJson<
      '/api/v1/auth/login',
      'post',
      { authenticated: boolean; csrf_token: string }
    >('/api/v1/auth/login', 'post', {
      body: { password, ...(loginName ? { login_name: loginName } : {}) }
    }),
  logout: () =>
    typedApiJson<'/api/v1/auth/logout', 'post', void>(
      '/api/v1/auth/logout',
      'post'
    ),
  eventSnapshot: () =>
    typedApiJson<'/api/v1/events/snapshot', 'get', EventSnapshot>(
      '/api/v1/events/snapshot',
      'get',
      { query: new URLSearchParams({ view: 'compact' }) }
    ),
  sessions: (includeTrashed = false, workspaceId?: string) =>
    typedApiJson<'/api/v1/sessions', 'get', ItemPage<SessionRecord>>(
      '/api/v1/sessions',
      'get',
      {
        query: new URLSearchParams({
          ...(includeTrashed ? { include_trashed: 'true' } : {}),
          ...(workspaceId ? { workspace_id: workspaceId } : {})
        })
      }
    ),
  // compact leaves out each job's inputs and results; the activity list
  // fetches a job's details when it is expanded.
  jobs: (
    limit = 40,
    scope: {
      sessionId?: string;
      kind?: string;
      compact?: boolean;
      cursor?: string;
    } = {}
  ) =>
    typedApiJson<'/api/v1/jobs', 'get', JobPage>('/api/v1/jobs', 'get', {
      query: new URLSearchParams({
        limit: String(limit),
        ...(scope.sessionId !== undefined
          ? { session_id: scope.sessionId }
          : {}),
        ...(scope.kind !== undefined ? { kind: scope.kind } : {}),
        ...(scope.compact ? { view: 'compact' } : {}),
        ...(scope.cursor ? { cursor: scope.cursor } : {})
      })
    }),
  capabilities: (refresh = false) =>
    typedApiJson<'/api/v1/capabilities', 'get', RuntimeCapabilities>(
      '/api/v1/capabilities',
      'get',
      refresh ? { query: new URLSearchParams({ refresh: 'true' }) } : {}
    )
};

export const translationProjectApi = {
  updateName: (
    projectId: string,
    body: { expected_revision: number; name: string },
    key: string
  ) =>
    apiJson<TranslationProjectPayload>(
      `/translation-projects/${encodeURIComponent(projectId)}`,
      {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', 'Idempotency-Key': key },
        body: JSON.stringify(body)
      }
    ),
  updateSource: (
    projectId: string,
    body: {
      expected_revision: number;
      expected_source_revision: number;
      checkpoint_artifact_id: string;
    },
    key: string
  ) =>
    apiJson<TranslationProjectPayload>(
      `/translation-projects/${encodeURIComponent(projectId)}/source`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'Idempotency-Key': key },
        body: JSON.stringify(body)
      }
    ),
  exportManifest: (id: string) =>
    apiJson<ProjectExportManifest>(
      `/translation-project-operations/${encodeURIComponent(id)}/exports/manifest`
    ),
  exportBundle: (id: string, digest: string, key: string) =>
    apiJson<ProjectExportBundle>(
      `/translation-project-operations/${encodeURIComponent(id)}/exports/bundle`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'Idempotency-Key': key },
        body: JSON.stringify({ expected_manifest_digest: digest })
      }
    ),
  previewOperation: (
    projectId: string,
    body: {
      selected_branch_ids: string[];
      expected_project_revision: number;
      action: ProjectOperation['action'];
      export_kind: ProjectOperation['export_kind'];
      mode?: 'missing' | 'all';
      expected_translation_artifact_ids?: Record<string, string>;
      outputs?: ('dub_audio' | 'dub_video' | 'subtitles')[];
      override_hold_ids?: string[];
      override_note?: string;
    },
    idempotencyKey: string
  ) =>
    apiJson<ProjectOperation>(
      `/translation-projects/${encodeURIComponent(projectId)}/operations/preview`,
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Idempotency-Key': idempotencyKey
        },
        body: JSON.stringify(body)
      }
    ),
  operations: (projectId: string, limit?: number) =>
    limit
      ? apiJson<ApiSchema<'ProjectOperationsResponse'>>(
          `/translation-projects/${encodeURIComponent(projectId)}/operations?limit=${limit}`
        )
      : typedApiJson<
          '/api/v1/translation-projects/{projectId}/operations',
          'get',
          ApiSchema<'ProjectOperationsResponse'>
        >('/api/v1/translation-projects/{projectId}/operations', 'get', {
          path: { projectId }
        }),
  operation: (id: string) =>
    apiJson<ProjectOperation>(
      `/translation-project-operations/${encodeURIComponent(id)}`
    ),
  executeOperation: (
    operation: ProjectOperation,
    accepted: string[],
    idempotencyKey: string
  ) =>
    apiJson<ProjectOperation>(
      `/translation-project-operations/${encodeURIComponent(operation.id)}/execute`,
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Idempotency-Key': idempotencyKey
        },
        body: JSON.stringify({
          preview_digest: operation.preview_digest,
          accepted_confirmations: accepted
        })
      }
    ),
  cancelOperation: (id: string, idempotencyKey: string) =>
    apiJson<ProjectOperation>(
      `/translation-project-operations/${encodeURIComponent(id)}/cancel`,
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Idempotency-Key': idempotencyKey
        },
        body: '{}'
      }
    ),
  retryOperation: (id: string, revision: number, idempotencyKey: string) =>
    apiJson<ProjectOperation>(
      `/translation-project-operations/${encodeURIComponent(id)}/retry-preview`,
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Idempotency-Key': idempotencyKey
        },
        body: JSON.stringify({ expected_project_revision: revision })
      }
    ),
  forSession: (sessionId: string, view: 'full' | 'compact' = 'full') =>
    apiJson<TranslationProjectPayload>(
      `/sessions/${sessionId}/translation-project${view === 'compact' ? '?view=compact' : ''}`
    ),
  releaseHold: (
    branchId: string,
    holdId: string,
    body: { expected_revision: number; note: string }
  ) =>
    apiJson<{ hold: BranchHold }>(
      `/translation-branches/${encodeURIComponent(branchId)}/holds/${encodeURIComponent(holdId)}/release`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body)
      }
    ),
  create: (
    sessionId: string,
    body: {
      checkpoint_artifact_id: string;
      expected_revision: number;
      name?: string;
      create_planned_branches?: boolean;
    },
    idempotencyKey: string
  ) =>
    apiJson<TranslationProjectPayload>(
      `/sessions/${sessionId}/translation-project`,
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Idempotency-Key': idempotencyKey
        },
        body: JSON.stringify(body)
      }
    ),
  addBranches: (
    projectId: string,
    body: {
      expected_revision: number;
      targets: {
        target_language: string;
        name?: string;
        carry_source_subtitle_settings?: boolean;
      }[];
    },
    idempotencyKey: string
  ) =>
    apiJson<TranslationProjectPayload>(
      `/translation-projects/${projectId}/branches`,
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Idempotency-Key': idempotencyKey
        },
        body: JSON.stringify(body)
      }
    )
};

export const sessionApi = {
  list: (includeTrashed = false, workspaceId?: string) =>
    appApi.sessions(includeTrashed, workspaceId),
  create: (body: ApiSchema<'SessionCreate'>, idempotencyKey?: string) =>
    typedApiJson<'/api/v1/sessions', 'post', SessionRecord>(
      '/api/v1/sessions',
      'post',
      {
        body,
        ...(idempotencyKey
          ? { headers: { 'Idempotency-Key': idempotencyKey } }
          : {})
      }
    ),
  forkAtCheckpoint: (
    sessionId: string,
    body: ApiSchema<'SessionForkRequest'>,
    idempotencyKey?: string
  ) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/forks',
      'post',
      ForkedSessionRecord
    >('/api/v1/sessions/{sessionId}/forks', 'post', {
      path: { sessionId },
      body,
      ...(idempotencyKey
        ? { headers: { 'Idempotency-Key': idempotencyKey } }
        : {})
    }),
  get: (sessionId: string) =>
    typedApiJson<'/api/v1/sessions/{sessionId}', 'get', SessionRecord>(
      '/api/v1/sessions/{sessionId}',
      'get',
      { path: { sessionId } }
    ),
  update: (
    sessionId: string,
    revision: number,
    body: ApiSchema<'SessionUpdate'>,
    idempotencyKey?: string
  ) =>
    typedApiJson<'/api/v1/sessions/{sessionId}', 'patch', SessionRecord>(
      '/api/v1/sessions/{sessionId}',
      'patch',
      {
        path: { sessionId },
        headers: {
          'If-Match': `"${revision}"`,
          ...(idempotencyKey ? { 'Idempotency-Key': idempotencyKey } : {})
        },
        body
      }
    ),
  trash: (sessionId: string, revision: number) =>
    typedApiJson<'/api/v1/sessions/{sessionId}', 'delete', SessionRecord>(
      '/api/v1/sessions/{sessionId}',
      'delete',
      {
        path: { sessionId },
        headers: { 'If-Match': `"${revision}"` }
      }
    ),
  restore: (sessionId: string, revision: number) =>
    typedApiJson<'/api/v1/sessions/{sessionId}/restore', 'post', SessionRecord>(
      '/api/v1/sessions/{sessionId}/restore',
      'post',
      {
        path: { sessionId },
        headers: { 'If-Match': `"${revision}"` }
      }
    ),
  checkFiles: (sessionId: string) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/reindex',
      'post',
      {
        reports: {
          artifact_id: string;
          name: string | null;
          status: 'missing' | 'changed' | 'escaped';
        }[];
      }
    >('/api/v1/sessions/{sessionId}/reindex', 'post', {
      path: { sessionId }
    }),
  outcome: (sessionId: string) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/outcome-plan',
      'get',
      OutcomePlan
    >('/api/v1/sessions/{sessionId}/outcome-plan', 'get', {
      path: { sessionId }
    }),
  updateOutcome: (
    sessionId: string,
    revision: number,
    value: OutcomePlan['value']
  ) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/outcome-plan',
      'put',
      OutcomePlan
    >('/api/v1/sessions/{sessionId}/outcome-plan', 'put', {
      path: { sessionId },
      headers: { 'If-Match': `"${revision}"` },
      body: { value }
    }),
  workflow: (sessionId: string) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/workflow',
      'get',
      WorkflowSnapshot
    >('/api/v1/sessions/{sessionId}/workflow', 'get', { path: { sessionId } }),
  /** The passages that cleaning left out of a text, by reason. */
  leftOut: (
    sessionId: string,
    artifactId: string,
    page: { reason?: string; offset?: number; limit: number }
  ) => {
    const query = new URLSearchParams({ limit: String(page.limit) });
    if (page.reason) query.set('reason', page.reason);
    if (page.offset) query.set('offset', String(page.offset));
    return apiJson<LeftOutPage>(
      `/api/v1/sessions/${encodeURIComponent(sessionId)}/sources/${encodeURIComponent(artifactId)}/left-out?${query}`
    );
  },
  /** Put passages back into the text, or forget that they were put back. */
  restoreLeftOut: (
    sessionId: string,
    artifactId: string,
    body: Record<string, unknown>
  ) =>
    apiJson<LeftOutRestored>(
      `/api/v1/sessions/${encodeURIComponent(sessionId)}/sources/${encodeURIComponent(artifactId)}/left-out/restore`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body)
      }
    ),
  settings: (sessionId: string, section: string) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/settings/{section}',
      'get',
      SettingsPayload
    >('/api/v1/sessions/{sessionId}/settings/{section}', 'get', {
      path: { sessionId, section }
    }),
  saveSettings: (
    sessionId: string,
    section: string,
    revision: number,
    value: Record<string, unknown>
  ) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/settings/{section}',
      'put',
      SettingsPayload
    >('/api/v1/sessions/{sessionId}/settings/{section}', 'put', {
      path: { sessionId, section },
      headers: { 'If-Match': `"${revision}"` },
      body: { value }
    }),
  patchSettings: (
    sessionId: string,
    section: string,
    revision: number,
    value: Record<string, unknown>
  ) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/settings/{section}',
      'patch',
      SettingsPayload
    >('/api/v1/sessions/{sessionId}/settings/{section}', 'patch', {
      path: { sessionId, section },
      headers: { 'If-Match': `"${revision}"` },
      body: { value }
    }),
  defaults: (
    section: string,
    scope: { workspaceId?: string; sessionId?: string } = {}
  ) =>
    typedApiJson<'/api/v1/defaults/{section}', 'get', GlobalDefaultsPayload>(
      '/api/v1/defaults/{section}',
      'get',
      {
        path: { section },
        query:
          scope.workspaceId || scope.sessionId
            ? {
                workspace_id: scope.workspaceId,
                session_id: scope.sessionId
              }
            : undefined
      }
    ),
  saveDefaults: (
    section: string,
    revision: number,
    value: Record<string, unknown>,
    workspaceId?: string
  ) =>
    typedApiJson<'/api/v1/settings/{settingKey}', 'put', GlobalDefaultsPayload>(
      '/api/v1/settings/{settingKey}',
      'put',
      {
        path: { settingKey: `defaults.${section}` },
        query: workspaceId ? { workspace_id: workspaceId } : undefined,
        headers: { 'If-Match': `"${revision}"` },
        body: { value }
      }
    ),
  stageImpact: (
    sessionId: string,
    stageKey: string,
    options: { audio?: boolean } = {}
  ) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/stages/{stageKey}/impact',
      'get',
      StageRerunImpact
    >('/api/v1/sessions/{sessionId}/stages/{stageKey}/impact', 'get', {
      path: { sessionId, stageKey },
      query: options.audio ? new URLSearchParams({ audio: '1' }) : undefined
    }),
  stageSettingsMismatches: (sessionId: string, stageKey: string) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/stages/{stageKey}/settings-mismatches',
      'get',
      StageSettingsMismatch
    >(
      '/api/v1/sessions/{sessionId}/stages/{stageKey}/settings-mismatches',
      'get',
      {
        path: { sessionId, stageKey }
      }
    ),
  runStage: (
    sessionId: string,
    stageKey: string,
    body: Record<string, unknown>
  ) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/stages/{stageKey}/run',
      'post',
      JobRecord
    >('/api/v1/sessions/{sessionId}/stages/{stageKey}/run', 'post', {
      path: { sessionId, stageKey },
      body
    }),
  previewOutputMix: (
    sessionId: string,
    body: ApiSchema<'OutputMixPreviewRequest'>,
    signal?: AbortSignal
  ) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/output-mix-preview',
      'post',
      JobRecord
    >('/api/v1/sessions/{sessionId}/output-mix-preview', 'post', {
      path: { sessionId },
      body,
      signal
    }),
  selectStageArtifact: (
    sessionId: string,
    stageKey: string,
    revision: number,
    artifactId: string | null
  ) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/stages/{stageKey}/selection',
      'put',
      StageSelectionReceipt
    >('/api/v1/sessions/{sessionId}/stages/{stageKey}/selection', 'put', {
      path: { sessionId, stageKey },
      headers: { 'If-Match': `"${revision}"` },
      body: { artifact_id: artifactId }
    }),
  stageArtifacts: (
    sessionId: string,
    stageKey: string,
    beforeVersion?: number | null
  ) => {
    const query = new URLSearchParams({ limit: '50' });
    if (beforeVersion != null)
      query.set('before_version', String(beforeVersion));
    return typedApiJson<
      '/api/v1/sessions/{sessionId}/stages/{stageKey}/artifacts',
      'get',
      StageArtifactPage
    >('/api/v1/sessions/{sessionId}/stages/{stageKey}/artifacts', 'get', {
      path: { sessionId, stageKey },
      query
    });
  },
  trashStageArtifact: (
    sessionId: string,
    stageKey: string,
    artifactId: string
  ) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/stages/{stageKey}/artifacts/{artifactId}',
      'delete',
      {
        stage_key: string;
        artifact_id: string;
        state: string;
        file_retained: boolean;
      }
    >(
      '/api/v1/sessions/{sessionId}/stages/{stageKey}/artifacts/{artifactId}',
      'delete',
      { path: { sessionId, stageKey, artifactId } }
    ),
  cancelJob: (jobId: string) =>
    typedApiJson<'/api/v1/jobs/{jobId}/cancel', 'post', JobRecord>(
      '/api/v1/jobs/{jobId}/cancel',
      'post',
      { path: { jobId } }
    ),
  ttsCatalogueCompact: (refresh = false, scope?: SpeechCatalogueScope) =>
    fetchTtsCatalogue<TtsCompactCatalogue>(refresh, scope, 'compact'),
  ttsServiceDetail: fetchTtsServiceDetail,
  voices: (scope?: SpeechCatalogueScope) =>
    typedApiJson<'/api/v1/voices', 'get', ItemPage<VoiceRecord>>(
      '/api/v1/voices',
      'get',
      { query: speechScopeQuery(scope) }
    ),
  uploadXttsModel: (
    modelId: string,
    files: File[],
    onProgress?: UploadProgressCallback,
    onTransferComplete?: UploadTransferCompleteCallback,
    workspaceId?: string
  ) =>
    uploadXttsModelBundle<XttsModelUpload>(
      modelId,
      files,
      workspaceId,
      onProgress,
      onTransferComplete
    ),
  xttsModels: (workspaceId?: string) =>
    typedApiJson<'/api/v1/services/tts/xtts/models', 'get', XttsModelCatalogue>(
      '/api/v1/services/tts/xtts/models',
      'get',
      { query: speechScopeQuery({ workspaceId }) }
    ),
  deleteXttsModel: (modelId: string, workspaceId?: string) =>
    typedApiJson<
      '/api/v1/services/tts/xtts/models/{modelId}',
      'delete',
      XttsModelDeletion
    >('/api/v1/services/tts/xtts/models/{modelId}', 'delete', {
      path: { modelId },
      query: speechScopeQuery({ workspaceId })
    }),
  providers: (sessionId?: string) =>
    typedApiJson<'/api/v1/providers', 'get', ItemPage<ProviderRecord>>(
      '/api/v1/providers',
      'get',
      { query: sessionId ? { session_id: sessionId } : undefined }
    ),
  providerModels: (providerId: string, sessionId?: string) =>
    typedApiJson<
      '/api/v1/providers/{providerId}/models',
      'get',
      ItemPage<ProviderModelRecord>
    >('/api/v1/providers/{providerId}/models', 'get', {
      path: { providerId },
      query: sessionId ? { session_id: sessionId } : undefined
    }),
  sources: (sessionId: string) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/sources',
      'get',
      ItemPage<SessionSource>
    >('/api/v1/sessions/{sessionId}/sources', 'get', {
      path: { sessionId }
    }),
  attachSource: (
    sessionId: string,
    sourceAssetId: string,
    sessionRevision: number,
    role = 'primary'
  ) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/sources',
      'post',
      {
        id: string;
        session_id: string;
        source_asset_id: string;
        role: string;
        is_current: boolean;
        revision: number;
        session_revision: number;
      }
    >('/api/v1/sessions/{sessionId}/sources', 'post', {
      path: { sessionId },
      headers: { 'If-Match': `"${sessionRevision}"` },
      body: { source_asset_id: sourceAssetId, role }
    }),
  detachSource: (sessionId: string, attachmentId: string, revision: number) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/sources/{attachmentId}',
      'delete',
      void
    >('/api/v1/sessions/{sessionId}/sources/{attachmentId}', 'delete', {
      path: { sessionId, attachmentId },
      headers: { 'If-Match': `"${revision}"` }
    }),
  downloadSourceUrl: (sessionId: string, url: string) =>
    typedApiJson<'/api/v1/sessions/{sessionId}/sources/url', 'post', JobRecord>(
      '/api/v1/sessions/{sessionId}/sources/url',
      'post',
      {
        path: { sessionId },
        body: { url }
      }
    ),
  documents: (sessionId: string) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/documents',
      'get',
      ItemPage<DocumentRecord>
    >('/api/v1/sessions/{sessionId}/documents', 'get', {
      path: { sessionId }
    }),
  agentRuns: (sessionId: string, kind?: string, signal?: AbortSignal) => {
    const query = new URLSearchParams();
    if (kind) query.set('kind', kind);
    return typedApiJson<
      '/api/v1/sessions/{sessionId}/agent-runs',
      'get',
      ItemPage<AgentRun>
    >('/api/v1/sessions/{sessionId}/agent-runs', 'get', {
      path: { sessionId },
      query,
      signal
    });
  },
  createAgentRun: (
    sessionId: string,
    sourceArtifactId: string,
    settings: Record<string, unknown>
  ) =>
    typedApiJson<'/api/v1/sessions/{sessionId}/agent-runs', 'post', AgentRun>(
      '/api/v1/sessions/{sessionId}/agent-runs',
      'post',
      {
        path: { sessionId },
        body: { source_artifact_id: sourceArtifactId, settings }
      }
    ),
  agentSteps: (runId: string, signal?: AbortSignal) =>
    typedApiJson<
      '/api/v1/agent-runs/{runId}/steps',
      'get',
      ItemPage<AgentStep>
    >('/api/v1/agent-runs/{runId}/steps', 'get', {
      path: { runId },
      signal
    }),
  resumeAgentRun: (runId: string) =>
    typedApiJson<
      '/api/v1/agent-runs/{runId}/resume',
      'post',
      Pick<AgentRun, 'id' | 'job_id' | 'status'>
    >('/api/v1/agent-runs/{runId}/resume', 'post', {
      path: { runId }
    }),
  acceptAgentRun: (runId: string) =>
    typedApiJson<'/api/v1/agent-runs/{runId}/accept', 'post', AgentRun>(
      '/api/v1/agent-runs/{runId}/accept',
      'post',
      { path: { runId } }
    ),
  /** The bytes of every project, by its id. */
  sizes: () =>
    apiJson<ApiSchema<'ProjectSizes'>>('/project-sizes').then(
      (answer) => answer.sizes
    ),
  space: (sessionId: string) =>
    apiJson<ApiSchema<'ProjectSpace'>>(`/sessions/${sessionId}/space`),
  clearSpace: (
    sessionId: string,
    kind: ApiSchema<'ProjectSpaceClear'>['kind']
  ) =>
    apiJson<ApiSchema<'ProjectSpaceCleared'>>(
      `/sessions/${sessionId}/space/clear`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ kind })
      }
    ),
  removeOutput: (sessionId: string, artifactId: string) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/outputs/{artifactId}',
      'delete',
      { deleted: boolean }
    >('/api/v1/sessions/{sessionId}/outputs/{artifactId}', 'delete', {
      path: { sessionId, artifactId }
    }),
  subtitleCatalog: (sessionId: string) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/subtitles/catalog',
      'get',
      SubtitleReviewCatalog
    >('/api/v1/sessions/{sessionId}/subtitles/catalog', 'get', {
      path: { sessionId }
    }),
  subtitleReview: (sessionId: string, artifactIds: string[]) => {
    const query = new URLSearchParams();
    for (const artifactId of artifactIds)
      query.append('artifact_id', artifactId);
    return typedApiJson<
      '/api/v1/sessions/{sessionId}/subtitles/review',
      'get',
      SubtitleReviewPayload
    >('/api/v1/sessions/{sessionId}/subtitles/review', 'get', {
      path: { sessionId },
      query
    });
  },
  subtitleEvidence: (
    sessionId: string,
    sourceArtifactId?: string,
    includeReferenced = false
  ) => {
    const query = new URLSearchParams();
    if (sourceArtifactId) query.set('source_artifact_id', sourceArtifactId);
    if (includeReferenced) query.set('include_referenced', 'true');
    const suffix = query.size ? `?${query.toString()}` : '';
    return apiJson<{
      session_id: string;
      items: SubtitleEvidenceProjection[];
    }>(
      `/api/v1/sessions/${encodeURIComponent(sessionId)}/subtitle-evidence${suffix}`
    ).then((result) => ({
      session_id: result.session_id,
      items: result.items.map(flattenSubtitleEvidence)
    }));
  },
  subtitleEvidenceRecord: (evidenceId: string, signal?: AbortSignal) =>
    apiJson<SubtitleEvidenceProjection>(
      `/api/v1/subtitle-evidence/${encodeURIComponent(evidenceId)}`,
      { signal }
    ).then(flattenSubtitleEvidence),
  requestSubtitleEvidence: (
    sessionId: string,
    body: {
      source_artifact_id: string;
      cue_id: number;
      reason: string;
      routes: SubtitleEvidenceRoute[];
      audio_model_ids?: string[];
      padding_before_ms?: number;
      padding_after_ms?: number;
      force_refresh?: boolean;
    }
  ) =>
    apiJson<SubtitleEvidenceProjection>(
      `/api/v1/sessions/${encodeURIComponent(sessionId)}/subtitle-evidence`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body)
      }
    ).then((result) => ({
      evidence: flattenSubtitleEvidence(result),
      job: result.job ?? undefined
    })),
  resolveSubtitleEvidence: (
    sessionId: string,
    evidenceId: string,
    body: {
      action: 'accepted' | 'edited' | 'deleted' | 'uncertain' | 'dismissed';
      candidate_id?: string;
      text?: string;
      note?: string;
      expected_revision?: string;
    }
  ) =>
    apiJson<SubtitleEvidenceProjection>(
      `/api/v1/sessions/${encodeURIComponent(sessionId)}/subtitle-evidence/${encodeURIComponent(evidenceId)}/resolve`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body)
      }
    ).then(flattenSubtitleEvidence),
  /** The captions of one stage as they are now, or nothing when it has none. */
  subtitleStage: async (sessionId: string, stage: string) => {
    type Stage = {
      revision_id: string;
      revision: number;
      segments: { start_ms: number | null }[];
    };
    const query = new URLSearchParams({ stage, rows: 'false' });
    const { stages } = await apiJson<{ stages: Record<string, Stage> }>(
      `/api/v1/sessions/${encodeURIComponent(sessionId)}/subtitles?${query}`
    );
    return stages[stage] as Stage | undefined;
  },
  /** What saving would do. It stores nothing. */
  checkSubtitleReview: (
    sessionId: string,
    stage: string,
    body: ApiSchema<'SubtitleReviewRequest'>
  ) => {
    type Listed = { count: number; first_numbers: number[] };
    return typedApiJson<
      '/api/v1/sessions/{sessionId}/subtitles/{stage}/review',
      'post',
      {
        mismatches?: {
          captions_without_source: Listed;
          source_captions_without_translation: Listed;
        };
      }
    >('/api/v1/sessions/{sessionId}/subtitles/{stage}/review', 'post', {
      path: { sessionId, stage },
      body: { ...body, dry_run: true }
    });
  },
  saveSubtitleReview: (
    sessionId: string,
    stage: string,
    body: ApiSchema<'SubtitleReviewRequest'>,
    idempotencyKey?: string
  ) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/subtitles/{stage}/review',
      'post',
      SavedSubtitleRevision
    >('/api/v1/sessions/{sessionId}/subtitles/{stage}/review', 'post', {
      path: { sessionId, stage },
      body,
      ...(idempotencyKey
        ? { headers: { 'Idempotency-Key': idempotencyKey } }
        : {})
    }),
  /** Save the rows exactly as they are shown; an export keeps them so. */
  saveSubtitleRows: (
    sessionId: string,
    stage: string,
    body: ApiSchema<'SubtitleRowsRequest'>,
    idempotencyKey?: string
  ) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/subtitles/{stage}/rows',
      'post',
      SavedSubtitleRevision
    >('/api/v1/sessions/{sessionId}/subtitles/{stage}/rows', 'post', {
      path: { sessionId, stage },
      body,
      ...(idempotencyKey
        ? { headers: { 'Idempotency-Key': idempotencyKey } }
        : {})
    }),
  /** Divide the whole text into rows anew, by the project's present limits. */
  laySubtitlesOutAgain: (
    sessionId: string,
    stage: string,
    body: ApiSchema<'SubtitleLayoutRequest'>,
    idempotencyKey: string
  ) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/subtitles/{stage}/layout',
      'post',
      SavedSubtitleRevision
    >('/api/v1/sessions/{sessionId}/subtitles/{stage}/layout', 'post', {
      path: { sessionId, stage },
      body,
      headers: { 'Idempotency-Key': idempotencyKey }
    }),
  saveSubtitlePassageReview: (
    sessionId: string,
    stage: string,
    body: {
      source_artifact_id: string;
      expected_source_hash: string;
      expected_revision: number;
      expected_composition_hash: string;
      passages: {
        id: string;
        text: string;
        speaker: string;
        start_ms: number;
        end_ms: number;
        starts_new_turn: boolean;
        deleted: boolean;
        review_state: 'clear' | 'uncertain';
        review_note: string;
      }[];
    },
    idempotencyKey?: string
  ) =>
    apiJson<{
      artifact_id: string;
      document_id: string;
      revision_id: string;
      revision: number;
    }>(
      `/api/v1/sessions/${encodeURIComponent(sessionId)}/subtitles/${encodeURIComponent(stage)}/passage-review`,
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          ...(idempotencyKey ? { 'Idempotency-Key': idempotencyKey } : {})
        },
        body: JSON.stringify(body)
      }
    ),
  subtitleEvidenceRoutes: (language?: string, sessionId?: string) => {
    const query = new URLSearchParams({
      ...(language ? { language } : {}),
      ...(sessionId ? { session_id: sessionId } : {})
    });
    return apiJson<{
      routes: SubtitleEvidenceRouteOption[];
      audio_models: Array<{
        id: string;
        model_id: string;
        provider_label: string;
        custom: boolean;
      }>;
      can_select_audio_models: boolean;
    }>(`/api/v1/subtitle-evidence/routes?${query}`);
  },
  subtitleSplitBoundaries: (
    sessionId: string,
    body: {
      source_artifact_id: string;
      segment_id: string;
      expected_revision: number;
      offset?: number;
    }
  ) =>
    apiJson<SubtitleSplitInspection>(
      `/api/v1/sessions/${encodeURIComponent(sessionId)}/subtitles/split-boundaries`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body)
      }
    )
};

export const sourceApi = {
  list: (includeTrashed = false, compact = false, workspaceId?: string) =>
    typedApiJson<'/api/v1/sources', 'get', ItemPage<SourceAsset>>(
      '/api/v1/sources',
      'get',
      {
        query: new URLSearchParams({
          include_trashed: String(includeTrashed),
          ...(workspaceId ? { workspace_id: workspaceId } : {}),
          ...(compact ? { view: 'compact' } : {})
        })
      }
    ),
  references: (sourceId: string, offset = 0) =>
    typedApiJson<
      '/api/v1/sources/{sourceAssetId}/references',
      'get',
      SourceReferencesPage
    >('/api/v1/sources/{sourceAssetId}/references', 'get', {
      path: { sourceAssetId: sourceId },
      query: { limit: 50, offset }
    }),
  rename: (source: SourceAsset, displayName: string) =>
    typedApiJson<'/api/v1/sources/{sourceAssetId}', 'patch', SourceAsset>(
      '/api/v1/sources/{sourceAssetId}',
      'patch',
      {
        path: { sourceAssetId: source.id },
        headers: { 'If-Match': `"${source.revision}"` },
        body: { display_name: displayName }
      }
    ),
  trash: (source: SourceAsset) =>
    typedApiJson<'/api/v1/sources/{sourceAssetId}', 'delete', SourceAsset>(
      '/api/v1/sources/{sourceAssetId}',
      'delete',
      {
        path: { sourceAssetId: source.id },
        headers: { 'If-Match': `"${source.revision}"` }
      }
    ),
  restore: (source: SourceAsset) =>
    typedApiJson<
      '/api/v1/sources/{sourceAssetId}/restore',
      'post',
      SourceAsset
    >('/api/v1/sources/{sourceAssetId}/restore', 'post', {
      path: { sourceAssetId: source.id },
      headers: { 'If-Match': `"${source.revision}"` }
    }),
  /** Deletes a source in the trash for good, with its file. */
  purge: (source: SourceAsset) =>
    typedApiJson<
      '/api/v1/sources/{sourceAssetId}/purge',
      'post',
      ApiSchema<'SourceDeleted'>
    >('/api/v1/sources/{sourceAssetId}/purge', 'post', {
      path: { sourceAssetId: source.id },
      headers: { 'If-Match': `"${source.revision}"` }
    })
};

type ArtifactPreviewPath =
  | '/api/v1/artifacts/{artifactId}/audio-preview'
  | '/api/v1/artifacts/{artifactId}/video-preview'
  | '/api/v1/artifacts/{artifactId}/waveform';

async function readOrPrepareArtifactPreview<T>(
  path: ArtifactPreviewPath,
  artifactId: string,
  query?: URLSearchParams,
  signal?: AbortSignal
): Promise<T> {
  const options = { path: { artifactId }, query, signal };
  try {
    return await typedApiJson<ArtifactPreviewPath, 'get', T>(
      path,
      'get',
      options
    );
  } catch (caught) {
    if (
      !(caught instanceof ApiError) ||
      caught.status !== 409 ||
      caught.code !== 'preview_preparation_required' ||
      typeof caught.details !== 'object' ||
      caught.details === null ||
      !('can_prepare' in caught.details) ||
      caught.details.can_prepare !== true
    ) {
      throw caught;
    }
    signal?.throwIfAborted();
    return typedApiJson<ArtifactPreviewPath, 'post', T>(path, 'post', options);
  }
}

export const artifactApi = {
  candidates: (
    mediaType: 'audio' | 'text',
    options: { sessionId?: string; outputOnly?: boolean; offset?: number } = {}
  ) => {
    const query = new URLSearchParams({
      view: 'compact',
      media_type: mediaType,
      limit: '100',
      offset: String(options.offset ?? 0)
    });
    if (options.sessionId) query.set('session_id', options.sessionId);
    if (options.outputOnly) query.set('output_only', 'true');
    return typedApiJson<'/api/v1/artifacts', 'get', ArtifactCandidatesPage>(
      '/api/v1/artifacts',
      'get',
      { query }
    );
  },
  upload: (file: File, sessionId?: string, purpose?: string) => {
    const body = new FormData();
    if (sessionId) body.set('session_id', sessionId);
    if (purpose) body.set('purpose', purpose);
    body.set('file', file);
    return typedApiJson<'/api/v1/uploads', 'post', { artifact_id: string }>(
      '/api/v1/uploads',
      'post',
      { body }
    );
  },
  list: (
    options: {
      sessionId?: string;
      limit?: number;
      includeDeleted?: boolean;
      outputOnly?: boolean;
      role?: string;
      offset?: number;
    } = {}
  ) => {
    const query = new URLSearchParams();
    if (options.sessionId) query.set('session_id', options.sessionId);
    if (options.limit) query.set('limit', String(options.limit));
    if (options.offset) query.set('offset', String(options.offset));
    if (options.includeDeleted) query.set('include_deleted', 'true');
    if (options.outputOnly) query.set('output_only', 'true');
    if (options.role) query.set('role', options.role);
    return typedApiJson<'/api/v1/artifacts', 'get', ArtifactPage>(
      '/api/v1/artifacts',
      'get',
      { query }
    );
  },
  context: (artifactId: string) =>
    typedApiJson<
      '/api/v1/artifacts/{artifactId}/context',
      'get',
      ArtifactContext
    >('/api/v1/artifacts/{artifactId}/context', 'get', {
      path: { artifactId }
    }),
  waveform: (artifactId: string, points = 1600, signal?: AbortSignal) =>
    readOrPrepareArtifactPreview<WaveformData>(
      '/api/v1/artifacts/{artifactId}/waveform',
      artifactId,
      new URLSearchParams({ points: String(points) }),
      signal
    ),
  waveformWindow: (
    artifactId: string,
    startMs: number,
    endMs: number,
    points = 3000,
    signal?: AbortSignal
  ) =>
    readOrPrepareArtifactPreview<WaveformData>(
      '/api/v1/artifacts/{artifactId}/waveform',
      artifactId,
      new URLSearchParams({
        points: String(points),
        start_ms: String(startMs),
        end_ms: String(endMs)
      }),
      signal
    ),
  videoPreview: (artifactId: string, signal?: AbortSignal) =>
    readOrPrepareArtifactPreview<AudioPreviewPreparation>(
      '/api/v1/artifacts/{artifactId}/video-preview',
      artifactId,
      undefined,
      signal
    ),
  audioPreview: (artifactId: string, signal?: AbortSignal) =>
    readOrPrepareArtifactPreview<AudioPreviewPreparation>(
      '/api/v1/artifacts/{artifactId}/audio-preview',
      artifactId,
      undefined,
      signal
    ),
  saveOptimizationReview: (
    artifactId: string,
    items: { index: number; text: string }[]
  ) =>
    typedApiJson<
      '/api/v1/artifacts/{artifactId}/optimization-review',
      'post',
      ArtifactRecord
    >('/api/v1/artifacts/{artifactId}/optimization-review', 'post', {
      path: { artifactId },
      body: { items }
    })
};

export const jobApi = {
  exports: async (sessionId: string, limit = 8) => {
    const pages = await Promise.all(
      ['export.create', 'export.variant'].map((kind) =>
        appApi.jobs(limit, { sessionId, kind })
      )
    );
    return {
      items: pages
        .flatMap((page) => page.items)
        .sort((a, b) => b.created_at.localeCompare(a.created_at))
        .slice(0, limit)
    };
  },
  get: (jobId: string, signal?: AbortSignal) =>
    typedApiJson<'/api/v1/jobs/{jobId}', 'get', JobRecord>(
      '/api/v1/jobs/{jobId}',
      'get',
      { path: { jobId }, signal }
    ),
  decideVideoTail: (jobId: string, action: 'stop' | 'extend') =>
    typedApiJson<'/api/v1/jobs/{jobId}/video-tail-decision', 'post', JobRecord>(
      '/api/v1/jobs/{jobId}/video-tail-decision',
      'post',
      { path: { jobId }, body: { action } }
    ),
  cancel: (jobId: string) => sessionApi.cancelJob(jobId),
  logs: (jobId: string, limit = 1000) =>
    typedApiJson<'/api/v1/jobs/{jobId}/logs', 'get', JobLogPage>(
      '/api/v1/jobs/{jobId}/logs',
      'get',
      {
        path: { jobId },
        query: new URLSearchParams({ limit: String(limit) })
      }
    )
};

export type GenerationSegmentChanges = Partial<
  ApiSchema<'GenerationSegmentUpdate'>
>;
export type GenerationSegmentBatchChange = {
  segment: Pick<GenerationSegment, 'id' | 'revision'>;
  changes: GenerationSegmentChanges;
};

export type SpeechBlockTopologyOperation = {
  action: 'split' | 'merge' | 'restore';
  segment_id?: string;
  left_segment_id?: string;
  right_segment_id?: string;
  cursor?: number;
  text_layer?: 'display' | 'speech';
  passage_boundary_id?: string;
  target_revision_id?: string;
};

export const generationApi = {
  controls: (sessionId: string) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/generation-controls',
      'get',
      GenerationControls
    >('/api/v1/sessions/{sessionId}/generation-controls', 'get', {
      path: { sessionId }
    }),
  summary: (sessionId: string, signal?: AbortSignal) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/generation/summary',
      'get',
      GenerationSummary
    >('/api/v1/sessions/{sessionId}/generation/summary', 'get', {
      path: { sessionId },
      signal
    }),
  runs: (
    sessionId: string,
    signal?: AbortSignal,
    options: { limit?: number; view?: 'full' | 'compact' } = {}
  ) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/generation-runs',
      'get',
      ItemPage<GenerationRun>
    >('/api/v1/sessions/{sessionId}/generation-runs', 'get', {
      path: { sessionId },
      query: new URLSearchParams(
        Object.entries(options).map(([key, value]) => [key, String(value)])
      ),
      signal
    }),
  run: (runId: string, signal?: AbortSignal) =>
    typedApiJson<'/api/v1/generation-runs/{runId}', 'get', GenerationRun>(
      '/api/v1/generation-runs/{runId}',
      'get',
      { path: { runId }, signal }
    ),
  segments: (sessionId: string, query: URLSearchParams, signal?: AbortSignal) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/generation-segments',
      'get',
      GenerationSegmentPage
    >('/api/v1/sessions/{sessionId}/generation-segments', 'get', {
      path: { sessionId },
      query,
      signal
    }),
  reviseSpeechBlocks: (
    sessionId: string,
    planRevisionId: string,
    operation: SpeechBlockTopologyOperation
  ) =>
    apiJson<SpeechBlockTopologyResult>(
      `/api/v1/sessions/${encodeURIComponent(sessionId)}/generation-plan/topology`,
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'If-Match': `"${planRevisionId}"`
        },
        body: JSON.stringify({
          expected_revision_id: planRevisionId,
          ...operation
        })
      }
    ),
  // An edit names the plan revision the page shows. Revisions share the
  // blocks they have in common, so a block ID alone no longer says which
  // plan is meant, and an edit made through a historical one must be refused.
  updateSegments: (
    sessionId: string,
    updates: GenerationSegmentBatchChange[],
    planRevisionId?: string | null
  ) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/generation-segments',
      'patch',
      { items: GenerationSegment[] }
    >('/api/v1/sessions/{sessionId}/generation-segments', 'patch', {
      path: { sessionId },
      ...(planRevisionId
        ? { query: { plan_revision_id: planRevisionId } }
        : {}),
      body: {
        updates: updates.map(({ segment, changes }) => ({
          id: segment.id,
          revision: segment.revision,
          changes
        }))
      }
    }),
  latestAssembly: (sessionId: string, signal?: AbortSignal) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/output-assemblies/latest',
      'get',
      { item: OutputAssembly | null }
    >('/api/v1/sessions/{sessionId}/output-assemblies/latest', 'get', {
      path: { sessionId },
      signal
    }),
  exportAudio: (sessionId: string, signal?: AbortSignal) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/export-audio',
      'get',
      ExportAudioDescription
    >('/api/v1/sessions/{sessionId}/export-audio', 'get', {
      path: { sessionId },
      signal
    }),
  updateSegment: (
    segment: GenerationSegment,
    changes: GenerationSegmentChanges,
    planRevisionId?: string | null
  ) =>
    typedApiJson<
      '/api/v1/generation-segments/{segmentId}',
      'patch',
      GenerationSegment
    >('/api/v1/generation-segments/{segmentId}', 'patch', {
      path: { segmentId: segment.id },
      ...(planRevisionId
        ? { query: { plan_revision_id: planRevisionId } }
        : {}),
      headers: { 'If-Match': `"${segment.revision}"` },
      body: changes
    }),
  selectTake: (segment: GenerationSegment, takeId: string) =>
    typedApiJson<
      '/api/v1/generation-segments/{segmentId}/takes/{takeId}/select',
      'post',
      { revision: number }
    >('/api/v1/generation-segments/{segmentId}/takes/{takeId}/select', 'post', {
      path: { segmentId: segment.id, takeId },
      headers: { 'If-Match': `"${segment.revision}"` }
    }),
  createStartAttempt: () => new ApiMutationAttempt(),
  start: (
    sessionId: string,
    operation: 'generate' | 'regenerate' | 'rvc',
    segmentIds: string[],
    generationRunId: string | null,
    runOverride: Record<string, unknown>,
    selectedSegmentOverride: Record<string, unknown> = {},
    speechPlanRevisionId: string | null = null,
    staleOnly = false,
    settingsSourceRunId: string | null = null,
    attempt?: ApiMutationAttempt,
    progress?: (value: AdmissionProgress) => void
  ) => {
    const body = {
      operation,
      segment_ids: segmentIds,
      generation_run_id: generationRunId,
      run_override: runOverride,
      selected_segment_override: selectedSegmentOverride,
      speech_plan_revision_id: speechPlanRevisionId,
      stale_only: staleOnly,
      settings_source_run_id: settingsSourceRunId
    };
    return admitGeneration(sessionId, body, { attempt, progress });
  },
  rvcModels: () =>
    typedApiJson<'/api/v1/rvc/models', 'get', RvcModelCatalogue>(
      '/api/v1/rvc/models',
      'get'
    ),
  runAction: (runId: string, action: 'pause' | 'resume' | 'cancel') => {
    if (action === 'pause') {
      return typedApiJson<
        '/api/v1/generation-runs/{runId}/pause',
        'post',
        GenerationRun
      >('/api/v1/generation-runs/{runId}/pause', 'post', {
        path: { runId }
      });
    }
    if (action === 'resume') {
      return typedApiJson<
        '/api/v1/generation-runs/{runId}/resume',
        'post',
        GenerationRun
      >('/api/v1/generation-runs/{runId}/resume', 'post', {
        path: { runId }
      });
    }
    return typedApiJson<
      '/api/v1/generation-runs/{runId}/cancel',
      'post',
      GenerationRun
    >('/api/v1/generation-runs/{runId}/cancel', 'post', {
      path: { runId }
    });
  },
  /** Continue a timing repair pass that accepted a repair and stopped. */
  continueTimingRepair: (runId: string) =>
    typedApiJson<
      '/api/v1/generation-runs/{runId}/repair-timing',
      'post',
      ApiSchema<'GenerationTimingRepairReceipt'>
    >('/api/v1/generation-runs/{runId}/repair-timing', 'post', {
      path: { runId },
      body: {}
    }),
  createAssembly: (
    sessionId: string,
    generationRunId: string | null,
    runOverride: Record<string, unknown> = {},
    audioVersionSide: 'before' | 'after' = 'after'
  ) =>
    typedApiJson<
      '/api/v1/sessions/{sessionId}/output-assemblies',
      'post',
      OutputAssembly
    >('/api/v1/sessions/{sessionId}/output-assemblies', 'post', {
      path: { sessionId },
      body: {
        generation_run_id: generationRunId,
        audio_version_side: audioVersionSide,
        run_override: runOverride
      }
    }),
  deleteRun: (runId: string) =>
    typedApiJson<'/api/v1/generation-runs/{runId}', 'delete', void>(
      '/api/v1/generation-runs/{runId}',
      'delete',
      { path: { runId } }
    )
};
