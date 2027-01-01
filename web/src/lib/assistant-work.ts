import { apiTimestamp } from './run-metrics';
import { apiJson } from './api';
import { languageLabel } from './language-registry';

/** A piece of work that an assistant took on over MCP and has not finished. */
export type AssistantWorkItem = {
  kind: 'subtitles' | 'source_cleaning' | 'speech_optimization' | 'media_edit';
  id: string;
  task: string;
  target_language: string | null;
  status: string;
  completed: number;
  total: number;
  created_at: string;
  last_activity_at: string;
  /** An assistant holds a part of it at this moment. */
  working: boolean;
  /** Nobody has touched it for a day. */
  idle: boolean;
  can_end: boolean;
};

const ROUTES: Record<AssistantWorkItem['kind'], string> = {
  subtitles: 'dispatch-runs',
  source_cleaning: 'source-cleaning-dispatch-runs',
  speech_optimization: 'speech-optimization-dispatch-runs',
  media_edit: 'media-edit-dispatch-runs'
};

export const assistantWorkApi = {
  list: (sessionId: string) =>
    apiJson<{ items: AssistantWorkItem[] }>(
      `/api/v1/sessions/${encodeURIComponent(sessionId)}/assistant-work`
    ),
  end: (item: Pick<AssistantWorkItem, 'kind' | 'id' | 'status'>) =>
    apiJson<unknown>(
      `/api/v1/${ROUTES[item.kind]}/${encodeURIComponent(item.id)}/terminate`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          expected_status: item.status,
          action: 'cancelled',
          reason: 'Ended by a person in the browser.'
        })
      }
    )
};

export function assistantWorkTitle(item: AssistantWorkItem): string {
  if (item.task === 'translation')
    return item.target_language
      ? `Translation into ${languageLabel(item.target_language)}`
      : 'Translation';
  return (
    (
      {
        correction: 'Correction of the subtitles',
        source_cleaning: 'Cleaning of the source text',
        speech_optimization: 'Preparing the text for speech',
        media_edit: 'Cuts in the recording'
      } as Record<string, string>
    )[item.task] ?? 'Work of an assistant'
  );
}

const count = (value: number, unit: string) =>
  `${value} ${unit}${value === 1 ? '' : 's'}`;

/** "40 minutes", "3 hours", "2 days"; empty for less than two minutes. */
function elapsed(moment: string, now: number): string {
  const minutes = Math.round((now - apiTimestamp(moment)) / 60_000);
  if (!Number.isFinite(minutes) || minutes < 2) return '';
  if (minutes < 60) return count(minutes, 'minute');
  const hours = Math.round(minutes / 60);
  return hours < 24
    ? count(hours, 'hour')
    : count(Math.round(hours / 24), 'day');
}

export function timeSince(moment: string, now = Date.now()): string {
  const since = elapsed(moment, now);
  return since ? `${since} ago` : 'just now';
}

export function assistantWorkState(
  item: AssistantWorkItem,
  now = Date.now()
): string {
  const done = item.total
    ? `${item.completed} of ${count(item.total, 'part')} done. `
    : '';
  if (item.status === 'finalizing')
    return `${done}The result is being put into the project.`;
  if (item.status === 'preparing')
    return 'Pandrator is preparing the text for the assistant.';
  if (item.working) return `${done}An assistant is working on it.`;
  return item.idle
    ? `${done}Nobody has worked on it for ${elapsed(item.last_activity_at, now) || 'a while'}.`
    : `${done}Waiting for the assistant, last heard ${timeSince(item.last_activity_at, now)}.`;
}
