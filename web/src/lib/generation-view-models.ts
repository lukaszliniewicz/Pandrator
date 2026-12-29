import type { AudioTake, GenerationSegment } from './api-models';

export type PlayableTake = AudioTake & {
  artifact_id: string;
};

export type ComparisonDecisionRow = {
  id: string;
  written: string;
  task?: string;
  signals: string[];
  spoken?: string;
  action?: string;
  confidence?: string | number;
  [key: string]: unknown;
};

export type ReadingBlock = {
  key: string;
  kind: string;
  items: GenerationSegment[];
  closed?: boolean;
};

/** Why two neighbours stay apart, in the server's words; null if they can be merged. */
export function mergeRefusal(
  left: GenerationSegment | undefined,
  right: GenerationSegment | undefined
): string | null {
  return left?.merge_blocked_reason ?? right?.merge_blocked_reason ?? null;
}
