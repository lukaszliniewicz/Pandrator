import type { WorkflowStage } from './api-models';

export const REASON_TITLES: Record<string, string> = {
  table_of_contents: 'Table of contents',
  publishing_details: 'Publishing details',
  running_head: 'Running heads',
  page_number: 'Page numbers',
  note: 'Notes',
  illustration_text: 'Text of illustrations',
  model_left_out: 'Left out by the language model'
};

export type LeftOutPassage = {
  id: string;
  text: string;
  reason: string;
  reason_words: string;
  /** Where it stood, in words: "Chapter 4, page 61". */
  place: string;
  first_words: string;
  count: number;
  /** Some words inside a passage that was kept: nothing to put back. */
  part?: boolean;
};

export type LeftOutChoice = {
  key: string;
  first_words: string;
  place: string;
  reason: string;
};

export type LeftOutPage = {
  clean_text_artifact_id: string;
  expected_content_hash: string;
  total: number;
  has_more: boolean;
  groups: { reason: string; label: string; count: number }[];
  entries: LeftOutPassage[];
  kept: LeftOutChoice[];
};

export type LeftOutRestored = {
  clean_text_artifact_id: string;
  restored_count?: number;
  placements?: { id: string; placed_at_end_of_chapter?: boolean }[];
  message?: string;
};

/** "14 passages, 3 % of the text", or nothing when all of it was kept. */
export function leftOutSummary(
  metadata: Record<string, unknown> | null | undefined
): string {
  const counts = metadata?.left_out_counts;
  if (!counts || typeof counts !== 'object') return '';
  const passages = Object.values(counts).reduce(
    (sum: number, count) => sum + (Number(count) || 0),
    0
  );
  if (!passages) return '';
  const share = Number(metadata?.left_out_word_share) || 0;
  const percent = share * 100;
  const part = !percent
    ? ''
    : percent < 1
      ? ', less than 1 % of the text'
      : `, ${Math.round(percent)} % of the text`;
  return `${passages} ${passages === 1 ? 'passage' : 'passages'}${part}`;
}

/** The cleaned text the project uses, if a cleaning has made one. */
export function cleanedText(stages: WorkflowStage[] | undefined) {
  return stages?.find((stage) => stage.key === 'clean_source')?.artifact;
}

/** One sentence for what has happened to the passages. */
export function restoredMessage(result: LeftOutRestored): string {
  const count = result.restored_count ?? 0;
  const moved = (result.placements ?? []).filter(
    (item) => item.placed_at_end_of_chapter
  ).length;
  const done =
    count === 1
      ? 'The passage is back in the text.'
      : `${count} passages are back in the text.`;
  const place = !moved
    ? ''
    : count === 1
      ? ' The paragraph it stood before is gone, so it is at the end of its chapter.'
      : ` ${moved} of them ${moved === 1 ? 'is' : 'are'} at the end of ${moved === 1 ? 'its chapter' : 'their chapters'}, because the next paragraph is gone.`;
  return `${done}${place} Prepare the text again to hear ${count === 1 ? 'it' : 'them'}.`;
}
