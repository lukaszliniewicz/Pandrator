import { ApiError } from './api';
import type { JobRecord } from './api-models';
import { jobApi } from './domain-api';

const EVERY_MS = 1_000;
const LONGEST_PAUSE_MS = 15_000;

type Following<T> = {
  signal: AbortSignal;
  /** Told on every answer, the last one included. */
  onupdate?: (value: T) => void;
  every?: number;
};

export function jobIsActive(job: Pick<JobRecord, 'status'>) {
  return ['queued', 'running', 'retrying', 'cancel_requested'].includes(
    job.status
  );
}

function pause(ms: number, signal: AbortSignal) {
  return new Promise<void>((resolve, reject) => {
    if (signal.aborted) return reject(signal.reason);
    const stop = () => {
      clearTimeout(timer);
      reject(signal.reason);
    };
    const timer = setTimeout(() => {
      signal.removeEventListener('abort', stop);
      resolve();
    }, ms);
    signal.addEventListener('abort', stop, { once: true });
  });
}

/** What was asked for is gone or not ours: asking again changes nothing. */
function isFinal(error: unknown) {
  return (
    error instanceof ApiError &&
    error.status >= 400 &&
    error.status < 500 &&
    ![408, 425, 429].includes(error.status)
  );
}

/**
 * Ask until the answer is no longer active. A request that fails is asked
 * again after a growing pause, so a short interruption goes unnoticed. The
 * signal ends it, with the page or the panel that shows it.
 */
export async function follow<T>(
  look: (signal: AbortSignal) => Promise<T>,
  isActive: (value: T) => boolean,
  { signal, onupdate, every = EVERY_MS }: Following<T>
): Promise<T> {
  let failures = 0;
  for (;;) {
    signal.throwIfAborted();
    let delay = every;
    try {
      const value = await look(signal);
      signal.throwIfAborted();
      failures = 0;
      onupdate?.(value);
      if (!isActive(value)) return value;
    } catch (error) {
      if (signal.aborted || isFinal(error)) throw error;
      failures += 1;
      delay = Math.min(LONGEST_PAUSE_MS, every * 2 ** failures);
    }
    await pause(delay, signal);
  }
}

/** Follow a job until it has succeeded, failed or been stopped. */
export function followJob(id: string, options: Following<JobRecord>) {
  return follow((signal) => jobApi.get(id, signal), jobIsActive, options);
}

/**
 * A preview or a waveform that may have to be made first: ask for it, follow
 * the job that makes it, and ask once more.
 */
export async function followPreparation<T extends { job_id?: unknown }>(
  look: (signal: AbortSignal) => Promise<T>,
  isReady: (value: T) => boolean,
  options: Following<JobRecord> & { onjob?: (id: string) => void }
): Promise<T> {
  const first = await look(options.signal);
  if (isReady(first)) return first;
  if (first.job_id) {
    const id = String(first.job_id);
    options.onjob?.(id);
    const job = await followJob(id, options);
    if (job.status === 'canceled')
      throw new Error('The preparation was stopped. You can start it again.');
    if (job.status !== 'succeeded')
      throw new Error(job.error_message || 'It could not be prepared.');
    const second = await look(options.signal);
    if (isReady(second)) return second;
  }
  throw new Error('It could not be prepared.');
}
