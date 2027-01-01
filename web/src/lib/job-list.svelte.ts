import type { JobRecord } from './api-models';
import { appApi } from './domain-api';
import { errorMessage } from './errors';
import {
  invalidates,
  invalidationBus,
  type InvalidationBatch
} from './invalidation';
import { isJobStatus } from './job-status';
import { apiTimestamp } from './run-metrics';

const PAGE = 40;
const MOST = 500;
const AGAIN_MS = 1_000;

const newest = (job: JobRecord) => apiTimestamp(job.created_at);
const behind = (job: JobRecord, other: JobRecord) =>
  newest(job) < newest(other) ||
  (newest(job) === newest(other) && job.id > other.id);

/**
 * The jobs of one view, of one project or of all of them, as far down as the
 * person asked for. It reads them again when jobs change, keeping the place.
 */
export class JobList {
  jobs = $state<JobRecord[]>([]);
  counts = $state<{ running: number; queued: number } | null>(null);
  /** False until the first answer: an empty list then means nothing is known. */
  loaded = $state(false);
  error = $state('');
  olderError = $state('');
  olderCursor = $state<string | null>(null);
  loadingOlder = $state(false);

  private reading = false;
  private again = false;
  private timer: ReturnType<typeof setTimeout> | undefined;
  private unsubscribe: (() => void) | undefined;
  private closed = false;

  constructor(private readonly sessionId?: string) {}

  /** Reads the list and follows changes until the returned function is called. */
  follow() {
    this.closed = false;
    this.unsubscribe = invalidationBus.subscribe((batch) => this.heard(batch));
    void this.refresh();
    return () => {
      this.closed = true;
      this.unsubscribe?.();
      clearTimeout(this.timer);
    };
  }

  async refresh() {
    if (this.reading) {
      this.again = true;
      return;
    }
    this.reading = true;
    try {
      const page = await appApi.jobs(
        Math.min(MOST, Math.max(PAGE, this.jobs.length)),
        { sessionId: this.sessionId, compact: true }
      );
      if (this.closed) return;
      const fresh = page.items;
      const next = page.next_cursor ?? null;
      const last = fresh.at(-1);
      // Rows further down than this answer stay, unless so many jobs arrived
      // that there would be a hole between the two.
      let kept: JobRecord[] = [];
      if (next && last && this.jobs.length && !behind(this.jobs[0], last)) {
        const ids = new Set(fresh.map((job) => job.id));
        kept = this.jobs.filter((job) => !ids.has(job.id) && behind(job, last));
      }
      this.jobs = [...fresh, ...kept];
      if (!kept.length) this.olderCursor = next;
      this.counts = page.counts ?? null;
      this.loaded = true;
      this.error = '';
    } catch (caught) {
      if (!this.closed) this.error = errorMessage(caught);
    } finally {
      this.reading = false;
      if (this.again && !this.closed) {
        this.again = false;
        clearTimeout(this.timer);
        this.timer = setTimeout(() => void this.refresh(), AGAIN_MS);
      }
    }
  }

  async older() {
    if (!this.olderCursor || this.loadingOlder) return;
    this.loadingOlder = true;
    this.olderError = '';
    try {
      const page = await appApi.jobs(PAGE, {
        sessionId: this.sessionId,
        compact: true,
        cursor: this.olderCursor
      });
      if (this.closed) return;
      const ids = new Set(this.jobs.map((job) => job.id));
      this.jobs = [
        ...this.jobs,
        ...page.items.filter((job) => !ids.has(job.id))
      ];
      this.olderCursor = page.next_cursor ?? null;
    } catch (caught) {
      if (!this.closed) this.olderError = errorMessage(caught);
    } finally {
      this.loadingOlder = false;
    }
  }

  private heard(batch: InvalidationBatch) {
    if (!batch.everything && !invalidates(batch, 'jobs', this.sessionId))
      return;
    for (const event of batch.events) {
      const job = this.jobs.find((item) => item.id === event.job_id);
      if (!job) continue;
      if (isJobStatus(event.status)) job.status = event.status;
      if (event.progress !== undefined) job.progress = Number(event.progress);
      if (event.detail !== undefined) job.progress_detail = event.detail;
    }
    // Progress alone comes about once a second: the rows above have it.
    if (batch.progressOnly) return;
    void this.refresh();
  }
}
