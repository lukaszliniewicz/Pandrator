import type { GenerationSegment, GenerationSegmentPage } from './api-models';

/** Keep blur/save and click/regenerate ordered without requiring a manual pause. */
export class GenerationEditQueue {
  private pending = new Set<Promise<unknown>>();
  private replacements = new Map<string, string>();
  private failures = new Map<string, unknown>();
  private tail: Promise<unknown> = Promise.resolve();

  get hasPending() {
    return this.pending.size > 0;
  }
  get hasFailures() {
    return this.failures.size > 0;
  }

  resolveId(id: string): string {
    const seen = new Set<string>();
    while (this.replacements.has(id) && !seen.has(id)) {
      seen.add(id);
      id = this.replacements.get(id)!;
    }
    return id;
  }

  recordReplacements(pairs: Iterable<readonly [string, string]>) {
    for (const [oldId, newId] of pairs) {
      if (oldId !== newId) this.replacements.set(oldId, newId);
    }
  }

  async save<T extends { id: string }>(
    oldId: string,
    operation: (currentId: string) => Promise<T>
  ): Promise<T> {
    // A content edit can clone the whole plan. Serialize saves so the next
    // blur uses the refreshed revision rather than racing its predecessor.
    const saving = this.tail
      .then(() => operation(this.resolveId(oldId)))
      .then(
        (updated) => {
          this.recordReplacements([
            [this.resolveId(oldId), updated.id],
            [oldId, updated.id]
          ]);
          for (const id of this.failures.keys()) {
            if (this.resolveId(id) === updated.id) this.failures.delete(id);
          }
          return updated;
        },
        (error: unknown) => {
          this.failures.set(oldId, error);
          throw error;
        }
      );
    this.tail = saving.catch(() => undefined);
    this.pending.add(saving);
    try {
      return await saving;
    } finally {
      this.pending.delete(saving);
    }
  }

  /** Wait for the saves on their way, whether they succeed or fail. */
  async settle(): Promise<void> {
    while (this.pending.size) await Promise.allSettled([...this.pending]);
  }

  /** Give up an edit that could not be saved; the stored text stays. */
  discard(id: string) {
    const current = this.resolveId(id);
    for (const failed of this.failures.keys())
      if (this.resolveId(failed) === current) this.failures.delete(failed);
  }

  async settledIds(ids: string[]): Promise<string[]> {
    while (this.pending.size) await Promise.all([...this.pending]);
    // A save may already have failed before the Regenerate click. Never
    // silently generate the old text after displaying a save error.
    if (this.failures.size) throw this.failures.values().next().value;
    return [...new Set(ids.map((id) => this.resolveId(id)))];
  }
}

type FetchPage = (query: URLSearchParams) => Promise<GenerationSegmentPage>;

/** Enumerate rows of the whole pinned plan, not just of a filtered viewport. */
async function collectSegmentIds(
  revisionId: string,
  fetchPage: FetchPage,
  filter: Record<string, string>,
  matches: (row: GenerationSegment) => boolean
): Promise<string[]> {
  const ids = new Set<string>();
  let cursor: number | null = null;
  const seen = new Set<number>();
  do {
    const query = new URLSearchParams({
      ...filter,
      plan_revision_id: revisionId,
      limit: '250'
    });
    if (cursor !== null) query.set('cursor', String(cursor));
    const page = await fetchPage(query);
    if (page.plan_revision_id !== revisionId) {
      throw new Error(
        'The speech plan changed. Refresh before regenerating these segments.'
      );
    }
    for (const row of page.items) {
      if (matches(row) && !row.removed) ids.add(row.id);
    }
    cursor = page.next_cursor;
    if (cursor !== null) {
      if (seen.has(cursor))
        throw new Error('The list of segments could not be paged safely.');
      seen.add(cursor);
    }
  } while (cursor !== null);
  return [...ids];
}

export function collectStaleSegmentIds(
  revisionId: string,
  fetchPage: FetchPage
) {
  return collectSegmentIds(
    revisionId,
    fetchPage,
    { status: 'stale' },
    (row) => row.status === 'stale'
  );
}

/** The marked rows, of the plan or of the takes that one run made for it. */
export function collectMarkedSegmentIds(
  revisionId: string,
  fetchPage: FetchPage,
  runId = ''
) {
  return collectSegmentIds(
    revisionId,
    fetchPage,
    { marked: 'true', ...(runId ? { generation_run_id: runId } : {}) },
    (row) => row.marked
  );
}
