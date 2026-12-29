import type { SubtitleReviewCatalogItem } from './api-models';
import { browserStorageKey } from './browser-identity';
import { remember, remembered } from './browser-storage';

const MAX_COLUMNS = 4;

/**
 * One column as it is remembered: the version being edited, the newest version
 * of a text, or one certain earlier version of it.
 */
export type RememberedColumn =
  'edited' | { document: string; artifact?: string };

function newest(
  items: readonly SubtitleReviewCatalogItem[],
  documentId: string
) {
  return items
    .filter((item) => item.document_id === documentId)
    .reduce<SubtitleReviewCatalogItem | undefined>(
      (best, item) => (!best || item.revision > best.revision ? item : best),
      undefined
    );
}

function storageKey(sessionId: string, documentId: string) {
  return browserStorageKey('subtitle-columns', `${sessionId}:${documentId}`);
}

export function rememberColumns(
  sessionId: string,
  artifactIds: readonly string[],
  editedId: string,
  items: readonly SubtitleReviewCatalogItem[]
) {
  const edited = items.find((item) => item.artifact_id === editedId);
  if (!edited) return;
  const columns = artifactIds.flatMap((id): RememberedColumn[] => {
    if (id === editedId) return ['edited'];
    const item = items.find((candidate) => candidate.artifact_id === id);
    if (!item) return [];
    return newest(items, item.document_id)?.artifact_id === id
      ? [{ document: item.document_id }]
      : [{ document: item.document_id, artifact: id }];
  });
  remember(storageKey(sessionId, edited.document_id), JSON.stringify(columns));
}

/** The versions a review opens with: as it was left, or a translation beside its source. */
export function openingColumns(
  sessionId: string,
  editedId: string,
  items: readonly SubtitleReviewCatalogItem[]
): string[] {
  const edited = items.find((item) => item.artifact_id === editedId);
  if (!edited) return [editedId];
  let columns: RememberedColumn[] | null = null;
  try {
    const parsed = JSON.parse(
      remembered(storageKey(sessionId, edited.document_id)) ?? 'null'
    );
    if (Array.isArray(parsed)) columns = parsed;
  } catch {
    /* What cannot be read counts as nothing remembered. */
  }
  const known = new Set(items.map((item) => item.artifact_id));
  const ids = columns
    ? columns.map((column) =>
        column === 'edited'
          ? editedId
          : column?.artifact && known.has(column.artifact)
            ? column.artifact
            : (newest(items, column?.document ?? '')?.artifact_id ?? '')
      )
    : [edited.source_artifact_id ?? '', editedId];
  const chosen = [...new Set(ids)].filter((id) => known.has(id));
  if (!chosen.includes(editedId)) chosen.push(editedId);
  return chosen.length > MAX_COLUMNS
    ? [...chosen.filter((id) => id !== editedId).slice(0, 3), editedId]
    : chosen;
}
