import type { SpeechPlanRevision } from './session-flow';

const names: [
  keyof NonNullable<SpeechPlanRevision['not_carried']>,
  string,
  string
][] = [
  ['texts', 'corrected text', 'corrected texts'],
  ['removed_blocks', 'removed block', 'removed blocks'],
  ['node_kinds', 'chapter or section mark', 'chapter or section marks']
];

/** What preparing a plan again could not take over from the version before. */
export function notCarriedText(counts: SpeechPlanRevision['not_carried']) {
  const parts = names
    .filter(([key]) => counts?.[key])
    .map(([key, one, many]) => {
      const count = counts?.[key] ?? 0;
      return `${count} ${count === 1 ? one : many}`;
    });
  if (!parts.length) return '';
  const last = parts.pop();
  const list = parts.length ? `${parts.join(', ')} and ${last}` : last;
  return `Not carried over from the version before: ${list}. Its text is divided into blocks differently now. The version before still has your edits.`;
}
