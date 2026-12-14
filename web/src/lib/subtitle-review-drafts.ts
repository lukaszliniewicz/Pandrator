import type {
  SpokenPassage,
  SubtitleReviewPayload,
  SubtitleSegment
} from './api-models';
import { browserStorageKey, onBrowserIdentityReset } from './browser-identity';

/** What a review says, record by record, for telling edits from a baseline. */
export type ReviewContent = {
  artifact: string;
  segments: string[];
  passages?: string[];
}[];
type Draft = {
  payload: SubtitleReviewPayload;
  baseline: ReviewContent;
  editableArtifactId: string;
};
/** A draft of an open editor is read from it when needed, not on each edit. */
const drafts = new Map<string, Draft | (() => Draft)>();
const MAX_DRAFTS = 10;
onBrowserIdentityReset(() => drafts.clear());

export function reviewDraftKey(sessionId: string, artifactId: string) {
  return browserStorageKey('subtitle-review', `${sessionId}:${artifactId}`);
}

export function recordContent(item: SubtitleSegment | SpokenPassage) {
  return JSON.stringify({
    ...item,
    speaker: item.speaker ?? '',
    starts_new_turn: Boolean(item.starts_new_turn),
    deleted: 'deleted' in item && Boolean(item.deleted),
    review_state: item.review_state ?? 'clear',
    review_note: item.review_note ?? ''
  });
}

export function reviewContent(
  payload: SubtitleReviewPayload | null
): ReviewContent {
  return (
    payload?.columns.map((column) => ({
      artifact: column.artifact_id,
      segments: column.segments.map(recordContent),
      passages: column.logical_passages?.map(recordContent)
    })) ?? []
  );
}

function sameTexts(
  left: readonly string[] = [],
  right: readonly string[] = []
) {
  return (
    left.length === right.length &&
    left.every((text, index) => text === right[index])
  );
}

export function sameReviewContent(left: ReviewContent, right: ReviewContent) {
  return (
    left.length === right.length &&
    left.every(
      (column, index) =>
        column.artifact === right[index].artifact &&
        sameTexts(column.segments, right[index].segments) &&
        sameTexts(column.passages, right[index].passages)
    )
  );
}

function segmentKey(segment: SubtitleSegment) {
  return segment.id || segment.draft_id;
}

export function cloneReview(
  payload: SubtitleReviewPayload
): SubtitleReviewPayload {
  const copy: SubtitleReviewPayload = JSON.parse(JSON.stringify(payload));
  for (const column of copy.columns) {
    const records = new Map(
      column.segments.map((segment) => [segmentKey(segment), segment])
    );
    for (const row of copy.rows) {
      row.cells[column.artifact_id] = (row.cells[column.artifact_id] ?? []).map(
        (segment) => records.get(segmentKey(segment)) ?? segment
      );
    }
  }
  return copy;
}

function copyDraft(draft: Draft): Draft {
  return { ...draft, payload: cloneReview(draft.payload) };
}

function storeDraft(key: string, draft: Draft | (() => Draft)) {
  drafts.delete(key);
  drafts.set(key, draft);
  while (drafts.size > MAX_DRAFTS) drafts.delete(drafts.keys().next().value!);
}

/** Keep the unsaved review of an open editor recoverable as it stands. */
export function holdReviewDraft(key: string, read: () => Draft) {
  storeDraft(key, read);
}

/**
 * Replace a held draft with a copy when its editor closes, so later changes
 * cannot reach it and the editor can be freed. A forgotten draft stays so.
 */
export function settleReviewDraft(key: string) {
  const held = drafts.get(key);
  if (typeof held === 'function') storeDraft(key, copyDraft(held()));
}

export function readReviewDraft(key: string) {
  const draft = drafts.get(key);
  if (!draft) return undefined;
  return copyDraft(typeof draft === 'function' ? draft() : draft);
}

export function forgetReviewDraft(key: string) {
  drafts.delete(key);
}

export function sameReviewSource(
  saved: SubtitleReviewPayload,
  current: SubtitleReviewPayload
) {
  return saved.columns.every((column) => {
    const fresh = current.columns.find(
      (item) => item.artifact_id === column.artifact_id
    );
    return (
      fresh &&
      fresh.revision_id === column.revision_id &&
      fresh.source_content_hash === column.source_content_hash &&
      (saved.edit_mode !== 'passages' ||
        fresh.composition_hash === column.composition_hash)
    );
  });
}
