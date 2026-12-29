import type { GenerationRun } from './api-models';

type RunState = Pick<GenerationRun, 'status' | 'pause_requested'>;

const PAUSING = ['pausing', 'pause_requested'];

/** Waiting, speaking, or finishing the passage before a pause. */
export function isUnderWay(run: RunState) {
  return ['queued', 'running', ...PAUSING].includes(run.status);
}

/** Asked to pause, with one passage still being spoken. */
export function isPausing(run: RunState) {
  return (
    PAUSING.includes(run.status) ||
    (run.status === 'running' && Boolean(run.pause_requested))
  );
}
