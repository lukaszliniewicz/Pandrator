import type {
  SpokenPassage,
  SubtitleReviewPayload,
  SubtitleSegment
} from './api-models';
import type { ReviewContent } from './subtitle-review-drafts';

type ReviewRecord = SubtitleSegment | SpokenPassage;
type Values = {
  text: string;
  speaker: string;
  start_ms: number;
  end_ms: number;
  starts_new_turn: boolean;
  review_state: string;
  review_note: string;
};

/** What somebody changed in one version, told apart from that version. */
export type ReviewChange = {
  id: string;
  unit: 'cue' | 'passage';
  kind: 'changed' | 'added' | 'deleted';
  /** Its place in the version that was edited, counted from 1. */
  number: number;
  before?: Values;
  after?: Values;
};

const FIELDS = [
  'text',
  'speaker',
  'start_ms',
  'end_ms',
  'starts_new_turn',
  'review_state',
  'review_note'
] as const;

export function recordKey(record: ReviewRecord) {
  return String(
    record.id || ('draft_id' in record ? record.draft_id : '') || ''
  );
}

function values(record: ReviewRecord): Values {
  return {
    text: record.text,
    speaker: record.speaker ?? '',
    start_ms: record.start_ms,
    end_ms: record.end_ms,
    starts_new_turn: Boolean(record.starts_new_turn),
    review_state: record.review_state ?? 'clear',
    review_note: record.review_note ?? ''
  };
}

export function editedRecords(
  payload: SubtitleReviewPayload | null,
  artifactId: string
): ReviewRecord[] {
  const column = payload?.columns.find(
    (item) => item.artifact_id === artifactId
  );
  return (
    (payload?.edit_mode === 'passages'
      ? column?.logical_passages
      : column?.segments) ?? []
  );
}

/** The changes a draft holds against the version it started from. */
export function reviewChanges(
  payload: SubtitleReviewPayload,
  baseline: ReviewContent,
  artifactId: string
): ReviewChange[] {
  const passages = payload.edit_mode === 'passages';
  const unit = passages ? ('passage' as const) : ('cue' as const);
  const saved = baseline.find((item) => item.artifact === artifactId);
  const texts = (passages ? saved?.passages : saved?.segments) ?? [];
  const before = new Map(
    texts.map((content, index) => {
      const record = JSON.parse(content) as ReviewRecord;
      return [recordKey(record), { record, number: index + 1 }];
    })
  );
  const changes: ReviewChange[] = [];
  const present = new Set<string>();
  editedRecords(payload, artifactId).forEach((record, index) => {
    const id = recordKey(record);
    if ('deleted' in record && record.deleted) return;
    present.add(id);
    const old = before.get(id);
    const after = values(record);
    if (!old)
      changes.push({ id, unit, kind: 'added', number: index + 1, after });
    else {
      const was = values(old.record);
      if (FIELDS.some((field) => was[field] !== after[field]))
        changes.push({
          id,
          unit,
          kind: 'changed',
          number: old.number,
          before: was,
          after
        });
    }
  });
  for (const [id, { record, number }] of before)
    if (!present.has(id))
      changes.push({
        id,
        unit,
        kind: 'deleted',
        number,
        before: values(record)
      });
  return changes.sort(
    (left, right) =>
      (left.before ?? left.after)!.start_ms -
      (right.before ?? right.after)!.start_ms
  );
}

/** The record of another version that a change belongs to, or undefined. */
export function matchingRecord<T extends ReviewRecord>(
  change: ReviewChange,
  records: readonly T[]
): T | undefined {
  const was = change.before;
  if (!was) return undefined;
  const same = records.find((record) => recordKey(record) === change.id);
  if (same) return same;
  let best: T | undefined;
  let shared = 0;
  for (const record of records) {
    const overlap =
      Math.min(record.end_ms, was.end_ms) -
      Math.max(record.start_ms, was.start_ms);
    if (overlap > shared) {
      best = record;
      shared = overlap;
    }
  }
  const length = Math.max(1, was.end_ms - was.start_ms);
  return best && shared * 2 >= Math.max(length, best.end_ms - best.start_ms)
    ? best
    : undefined;
}

function changedFields(change: ReviewChange) {
  const { before, after } = change;
  return before && after
    ? FIELDS.filter((field) => before[field] !== after[field])
    : [];
}

/** Whether the other version still says what the change started from. */
export function untouched(change: ReviewChange, record: ReviewRecord) {
  const now = values(record);
  return changedFields(change).every(
    (field) => now[field] === change.before![field]
  );
}

export function isPutBack(change: ReviewChange, record: ReviewRecord) {
  const now = values(record);
  return changedFields(change).every(
    (field) => now[field] === change.after![field]
  );
}

/** Write the changed fields into the record; what was not changed stays. */
export function putBack(change: ReviewChange, record: ReviewRecord) {
  Object.assign(
    record,
    Object.fromEntries(
      changedFields(change).map((field) => [field, change.after![field]])
    )
  );
}

/** The changes beside the text, in words. */
export function otherChanges(change: ReviewChange) {
  return changedFields(change).flatMap((field) => {
    const before = change.before![field];
    const after = change.after![field];
    if (field === 'speaker')
      return `Speaker: ${before || 'none'} → ${after || 'none'}`;
    if (field === 'start_ms') return `Start: ${before} → ${after} ms`;
    if (field === 'end_ms') return `End: ${before} → ${after} ms`;
    if (field === 'starts_new_turn')
      return after ? 'Starts a new utterance' : 'No new utterance here';
    if (field === 'review_state')
      return after === 'uncertain' ? 'Needs another check' : 'Checked';
    if (field === 'review_note') return `Note: ${after || 'removed'}`;
    return [];
  });
}

export type RecordProblem = 'time' | 'text';

export function recordProblem(record: ReviewRecord): RecordProblem | null {
  if (
    !Number.isInteger(record.start_ms) ||
    !Number.isInteger(record.end_ms) ||
    record.start_ms < 0 ||
    record.end_ms <= record.start_ms
  )
    return 'time';
  return record.text.trim() ? null : 'text';
}
