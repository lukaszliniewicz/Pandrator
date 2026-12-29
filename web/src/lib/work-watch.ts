import type { JobRecord } from './api-models';
import { isStorageWait } from './job-status';
import { apiTimestamp } from './run-metrics';

/** What a person is told when work they left alone has come to its end. */
export type WorkNotice = {
  key: string;
  state: 'finished' | 'failed' | 'waiting';
  project: string;
  text: string;
  href: string;
};

/** Shorter work is still being looked at. */
const LONG_MS = 60_000;
/** The next step of a project starts within a moment; only the last one speaks. */
const SETTLED_MS = 4_000;
/** The times and the reason of an ended job come with a request of their own. */
const DETAILS_MS = 60_000;

const DONE: Record<string, string> = {
  'generation.run': 'The narration is done.',
  'generation.repair-existing': 'The timing of the voiceover is corrected.',
  'outputs.refresh': 'The audio is put together.',
  'export.create': 'The export is ready.',
  'project.exports.bundle': 'The exports are ready to download.',
  'session.bundle.export': 'The copy of the project is ready.',
  'dubbing.transcribe': 'The transcript is ready.',
  'transcription.quick': 'The transcript is ready.',
  'dubbing.translate': 'The translation is ready.',
  'dubbing.correct': 'The corrected text is ready.',
  'source.clean': 'The cleaned text is ready.',
  'text.prepare': 'The text is ready for narration.',
  'rvc.convert': 'The converted recording is ready.',
  'sound.mix': 'The mix is ready.'
};

const isActive = (job: JobRecord) =>
  ['queued', 'running', 'cancel_requested'].includes(job.status);
const needsDecision = (job: JobRecord) =>
  job.status === 'failed' && job.error_code === 'VideoTailExtensionRequired';
const projectId = (job: JobRecord) => job.project?.id ?? job.session_id ?? '';

/** How far the longest work under way is, from 0 to 100; null without any. */
export function workProgress(jobs: JobRecord[]): number | null {
  const running = jobs
    .filter((job) => job.status === 'running' && job.progress > 0)
    .sort(
      (left, right) =>
        apiTimestamp(left.started_at) - apiTimestamp(right.started_at)
    )[0];
  return running
    ? Math.max(0, Math.min(99, Math.floor(running.progress * 100)))
    : null;
}

type Work = {
  started: number;
  /** By this computer's clock, for work whose times are not known here. */
  seen: number;
  ended: Map<string, JobRecord>;
  quietSince: number | null;
};

/**
 * Follows the jobs a page receives and says which work has ended. Work that
 * was over when the page opened, or that somebody cancelled, says nothing;
 * the steps of one project speak once, when the last of them is done.
 */
export class WorkWatch {
  private active = new Set<string>();
  private work = new Map<string, Work>();
  private waiting = new Set<string>();

  reset() {
    this.active.clear();
    this.work.clear();
    this.waiting.clear();
  }

  /** What is new, and in how many milliseconds to ask again. */
  look(jobs: JobRecord[], now = Date.now()) {
    const notices: WorkNotice[] = [];
    const busy = new Set<string>();
    for (const job of jobs) {
      const key = projectId(job) || job.id;
      if (isActive(job)) {
        busy.add(key);
        this.active.add(job.id);
        const started = apiTimestamp(job.started_at);
        const work = this.work.get(key);
        if (!work)
          this.work.set(key, {
            started: Number.isNaN(started) ? Infinity : started,
            seen: now,
            ended: new Map(),
            quietSince: null
          });
        else {
          work.quietSince = null;
          if (!Number.isNaN(started))
            work.started = Math.min(work.started, started);
        }
        if (isStorageWait(job)) {
          if (!this.waiting.has(job.id)) {
            this.waiting.add(job.id);
            notices.push(
              this.notice(job, 'waiting', 'It waits for free disk space.')
            );
          }
        } else this.waiting.delete(job.id);
      } else {
        // The event that ends a job comes first, its times a moment later.
        const work = this.work.get(key);
        if (this.active.delete(job.id) || work?.ended.has(job.id))
          work?.ended.set(job.id, job);
      }
    }
    let again: number | null = null;
    for (const [key, work] of this.work) {
      if (busy.has(key)) continue;
      work.quietSince ??= now;
      const notice = this.outcome(work);
      const complete =
        notice?.state === 'finished' ||
        [...work.ended.values()].every((job) => job.finished_at);
      const left = work.quietSince + (complete ? SETTLED_MS : DETAILS_MS) - now;
      if (left > 0) {
        again = Math.min(again ?? left, left);
        continue;
      }
      this.work.delete(key);
      if (notice) notices.push(notice);
    }
    return { notices, again };
  }

  private outcome(work: Work): WorkNotice | null {
    const ended = [...work.ended.values()].sort(
      (left, right) =>
        apiTimestamp(left.finished_at) - apiTimestamp(right.finished_at)
    );
    const last = ended.at(-1);
    if (!last || last.status === 'canceled') return null;
    const decision = ended.find(needsDecision);
    if (decision)
      return this.notice(
        decision,
        'waiting',
        'The sound is longer than the video. Choose how the export ends.'
      );
    // Never a time of the server less one of this computer: clocks differ.
    const started = ended
      .map((job) => apiTimestamp(job.started_at))
      .filter((time) => !Number.isNaN(time));
    const duration =
      apiTimestamp(last.finished_at) - Math.min(work.started, ...started);
    const watched = (work.quietSince ?? work.seen) - work.seen;
    if (!(duration >= LONG_MS || watched >= LONG_MS)) return null;
    // Exports run side by side: only a later run of its kind makes up for a failure.
    const failed = ended.findLast(
      (job) =>
        job.status === 'failed' &&
        !ended.some(
          (other) =>
            other.kind === job.kind &&
            other.status === 'succeeded' &&
            apiTimestamp(other.started_at) >= apiTimestamp(job.finished_at)
        )
    );
    if (failed)
      return this.notice(
        failed,
        'failed',
        failed.error_message?.split('\n')[0] || 'See what happened.'
      );
    return this.notice(
      last,
      'finished',
      DONE[last.kind] ?? 'The work is done.'
    );
  }

  private notice(
    job: JobRecord,
    state: WorkNotice['state'],
    text: string
  ): WorkNotice {
    const project = projectId(job);
    return {
      key: `${job.id}:${state}`,
      state,
      project: job.project?.name ?? '',
      text: text.length > 180 ? `${text.slice(0, 179)}…` : text,
      href: project
        ? `/sessions/${project}`
        : job.kind === 'transcription.quick'
          ? '/transcribe'
          : '/activity'
    };
  }
}
