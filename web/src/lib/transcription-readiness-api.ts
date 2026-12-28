import { apiJson } from './api';
import type { components } from './api.generated';

type AssetStatus =
  'cached' | 'missing' | 'unresolved' | 'not_required' | 'will_download';

/** Whether a transcription with these settings can start, or what is missing. */
export type TranscriptionAnswer = components['schemas']['TranscriptionAnswer'];

export type TranscriptionReadiness = {
  scope: 'local_model_files';
  status: AssetStatus;
  ready: boolean | null;
  engine: string;
  runtime_check_required: boolean;
  assets: {
    kind: string;
    id: string;
    status: AssetStatus;
    verification: string;
    /** Set on a missing model that only an Administrator's run may download. */
    download?: 'administrator_required';
  }[];
  answer: TranscriptionAnswer;
};

export function checkTranscriptionFiles(
  sessionId: string,
  settings: Record<string, unknown>,
  signal?: AbortSignal
) {
  return apiJson<TranscriptionReadiness>(
    `/api/v1/sessions/${encodeURIComponent(sessionId)}/transcription-readiness`,
    { method: 'POST', body: JSON.stringify({ settings }), signal }
  );
}

/** The same question for a project, or without one for the saved defaults. */
export async function askTranscription(
  settings: Record<string, unknown>,
  options: {
    sessionId?: string;
    workspaceId?: string;
    wordTimes?: boolean;
    signal?: AbortSignal;
  } = {}
): Promise<TranscriptionAnswer> {
  const { sessionId, workspaceId, wordTimes = true, signal } = options;
  if (sessionId)
    return (await checkTranscriptionFiles(sessionId, settings, signal)).answer;
  const query = workspaceId
    ? `?workspace_id=${encodeURIComponent(workspaceId)}`
    : '';
  return apiJson<TranscriptionAnswer>(
    `/api/v1/transcription-readiness${query}`,
    {
      method: 'POST',
      body: JSON.stringify({ settings, word_times: wordTimes }),
      signal
    }
  );
}
