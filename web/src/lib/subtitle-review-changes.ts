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
  /** Whose text it is: the source and its translation can stand side by side. */
  document?: string;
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
  const document = payload.columns.find(
    (item) => item.artifact_id === artifactId
  )?.document_id;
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
      changes.push({
        id,
        document,
        unit,
        kind: 'added',
        number: index + 1,
        after
      });
    else {
      const was = values(old.record);
      if (FIELDS.some((field) => was[field] !== after[field]))
        changes.push({
          id,
          document,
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
        document,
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

type Span = Pick<Values, 'start_ms' | 'end_ms'>;
const shared = (one: Span, other: Span) =>
  Math.min(one.end_ms, other.end_ms) - Math.max(one.start_ms, other.start_ms);
/** Whether both stand at the same place: they share more than half of the longer one. */
const samePlace = (one: Span, other: Span) =>
  shared(one, other) * 2 >
  Math.max(1, one.end_ms - one.start_ms, other.end_ms - other.start_ms);

/** The records of the version that a draft started from. */
export function savedRecords(
  payload: SubtitleReviewPayload,
  baseline: ReviewContent,
  artifactId: string
): ReviewRecord[] {
  const saved = baseline.find((item) => item.artifact === artifactId);
  const texts =
    payload.edit_mode === 'passages' ? saved?.passages : saved?.segments;
  return (texts ?? []).map((content) => JSON.parse(content) as ReviewRecord);
}

/**
 * Changes kept from before, with those made since: one entry for each record.
 * A field changed twice keeps its latest wording, the others keep theirs.
 * `records` are those of the version in which the new changes were made. Captions
 * can overlap, so a place in time alone does not say that two are the same one.
 */
export function mergeChanges(
  kept: readonly ReviewChange[],
  made: readonly ReviewChange[],
  records: readonly ReviewRecord[]
): ReviewChange[] {
  const left = [...kept];
  const recordOf = new Map(
    kept.map((old) => [old, matchingRecord(old, records)])
  );
  const sameAddition = (old: ReviewChange, change: ReviewChange) =>
    !old.before &&
    !change.before &&
    old.after!.start_ms === change.after!.start_ms &&
    old.after!.end_ms === change.after!.end_ms;
  const merged = made.map((change) => {
    const index = left.findIndex((old) => {
      if (
        old.unit !== change.unit ||
        (old.document ?? change.document) !== change.document
      )
        return false;
      const record = recordOf.get(old);
      return record
        ? recordKey(record) === change.id
        : sameAddition(old, change);
    });
    if (index < 0) return change;
    const [old] = left.splice(index, 1);
    if (!old.before || !old.after || !change.before || !change.after)
      return change;
    const both = {
      ...change,
      before: { ...change.before },
      after: { ...change.after }
    };
    const again = new Set(changedFields(change));
    for (const field of changedFields(old))
      if (!again.has(field)) {
        Object.assign(both.before, { [field]: old.before[field] });
        Object.assign(both.after, { [field]: old.after[field] });
      }
    return both;
  });
  return [...left, ...merged];
}

/** The record of another version that a change belongs to, or undefined. */
export function matchingRecord<T extends ReviewRecord>(
  change: ReviewChange,
  records: readonly T[]
): T | undefined {
  const was = change.before;
  if (!was) return undefined;
  const same = records.find((record) => recordKey(record) === change.id);
  // Passages are numbered anew in every version, so the number alone says nothing.
  if (same && (change.unit === 'cue' || samePlace(same, was))) return same;
  let best: T | undefined;
  for (const record of records)
    if (shared(record, was) > (best ? shared(best, was) : 0)) best = record;
  return best && samePlace(best, was) ? best : undefined;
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
  // Something that was deleted is still there.
  if (!change.after) return false;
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
