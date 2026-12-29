import type {
  SubtitleReviewColumn,
  SubtitleReviewPayload,
  SpokenPassage,
  SubtitleSegment
} from './api-models';
import {
  cloneReview,
  recordContent,
  sameReviewContent,
  type ReviewContent
} from './subtitle-review-drafts';
import { carryActiveRevisionIds } from './subtitle-review-selection';

const MAX_UNDO = 100;

type ReviewSnapshot = {
  /** Shares its parts with other snapshots: clone it before editing it. */
  payload: SubtitleReviewPayload;
  content: ReviewContent;
};

function copyJson<T>(value: T): T {
  return JSON.parse(JSON.stringify(value));
}

function copyRecord(record: SubtitleSegment | SpokenPassage) {
  const copy = copyJson(record);
  return { copy, content: recordContent(copy) };
}

function copyColumn(column: SubtitleReviewColumn): SubtitleReviewColumn {
  return copyJson({ ...column, segments: [], logical_passages: undefined });
}

function cached<T>(read: () => T) {
  const value = $derived.by(read);
  return {
    get value() {
      return value;
    }
  };
}

/**
 * The review being edited, its unsaved state and its undo history.
 *
 * Each cue and passage keeps a copy that is renewed only when that record
 * changes, so a key press costs one record and not the whole review.
 */
export class SubtitleReviewEdits {
  #payload = $state<SubtitleReviewPayload | null>(null);
  baseline = $state.raw<ReviewContent | null>(null);
  #history = $state.raw<ReviewSnapshot[]>([]);
  /** The review as it was when the field in use was entered. */
  #visit = $state.raw<ReviewSnapshot | null>(null);
  #copies = new WeakMap<object, { readonly value: unknown }>();
  #snapshot = $derived.by(() => this.#takeSnapshot());
  readonly dirty = $derived(
    Boolean(
      this.#snapshot &&
      this.baseline &&
      !sameReviewContent(this.#snapshot.content, this.baseline)
    )
  );

  get payload() {
    return this.#payload;
  }

  set payload(value: SubtitleReviewPayload | null) {
    this.#payload = value;
    this.#keepCopies();
  }

  /** The columns as they stand, for reading without following each record. */
  get current() {
    return this.#snapshot?.payload ?? null;
  }

  get canUndo() {
    return this.#history.length > 0 || this.#visitChanged();
  }

  /** A field was entered: what is typed until it is left is one step. */
  enterField() {
    this.#endVisit();
    this.#visit = this.#snapshot;
  }

  /** Remember the current state for Undo, unless it is already the last one. */
  checkpoint() {
    this.#endVisit();
    this.#remember(this.#snapshot);
  }

  undo() {
    const visit = this.#visit;
    const previous =
      visit && this.#visitChanged() ? visit : this.#history.at(-1);
    if (!previous) return false;
    if (previous !== visit) this.#history = this.#history.slice(0, -1);
    const restored = cloneReview(previous.payload);
    carryActiveRevisionIds(restored.columns, this.payload?.columns ?? []);
    this.payload = restored;
    // The field may still be in use: typing on in it is a step of its own.
    if (visit) this.#visit = this.#snapshot;
    return true;
  }

  forgetUndo() {
    this.#history = [];
    if (this.#visit) this.#visit = this.#snapshot;
  }

  #visitChanged() {
    const now = this.#snapshot;
    return Boolean(
      this.#visit && now && !sameReviewContent(this.#visit.content, now.content)
    );
  }

  #endVisit() {
    if (this.#visitChanged()) this.#remember(this.#visit);
    this.#visit = null;
  }

  #remember(snapshot: ReviewSnapshot | null) {
    if (!snapshot) return;
    const last = this.#history.at(-1);
    if (last && sameReviewContent(last.content, snapshot.content)) return;
    this.#history = [...this.#history.slice(1 - MAX_UNDO), snapshot];
  }

  /**
   * Svelte does not track a derived value in the reaction that creates it, so
   * the copies are made here and not while taking a snapshot. A cue added later
   * by a split or merge has none and is read again with each snapshot.
   */
  #keepCopies() {
    const keep = <T extends object>(source: T, read: (source: T) => unknown) =>
      this.#copies.set(
        source,
        cached(() => read(source))
      );
    const payload = this.#payload;
    if (!payload) return;
    keep(payload.rows, copyJson);
    for (const column of payload.columns) {
      keep(column, copyColumn);
      for (const item of column.segments) keep(item, copyRecord);
      for (const item of column.logical_passages ?? []) keep(item, copyRecord);
    }
  }

  #copyOf<T extends object, R>(source: T, read: (source: T) => R): R {
    const kept = this.#copies.get(source);
    return kept ? (kept.value as R) : read(source);
  }

  #takeSnapshot(): ReviewSnapshot | null {
    const payload = this.#payload;
    if (!payload) return null;
    const content: ReviewContent = [];
    const columns = payload.columns.map((column) => {
      const segments = column.segments.map((item) =>
        this.#copyOf(item, copyRecord)
      );
      const passages = column.logical_passages?.map((item) =>
        this.#copyOf(item, copyRecord)
      );
      content.push({
        artifact: column.artifact_id,
        segments: segments.map((item) => item.content),
        passages: passages?.map((item) => item.content)
      });
      return {
        ...this.#copyOf(column, copyColumn),
        segments: segments.map((item) => item.copy as SubtitleSegment),
        logical_passages: passages?.map((item) => item.copy as SpokenPassage)
      };
    });
    return {
      payload: {
        ...payload,
        columns,
        rows: this.#copyOf(payload.rows, copyJson)
      },
      content
    };
  }
}
