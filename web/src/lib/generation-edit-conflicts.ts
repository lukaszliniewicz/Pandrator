import type { GenerationSegment } from './api-models';
import type { GenerationSegmentChanges } from './domain-api';

type Values = Record<string, unknown>;

/** A change that the server or this page refused, with the row it was made on. */
export type RefusedEdit = {
  changes: GenerationSegmentChanges;
  seen: Partial<GenerationSegment>;
};

const TEXTS = ['text', 'optimized_text'];

/** The fields that decide whether a change still fits the row. */
function touched(changes: Values) {
  const fields = Object.keys(changes);
  // A new written text clears the spoken one, so either of them counts.
  return fields.some((field) => TEXTS.includes(field))
    ? [...new Set([...TEXTS, ...fields])]
    : fields;
}

function same(one: unknown, other: unknown) {
  return JSON.stringify(one ?? null) === JSON.stringify(other ?? null);
}

/**
 * Says what somebody else stored in a passage since this change was made, or
 * nothing. The change is sent on top of the newest revision that the page
 * knows, so the server cannot see that it replaces a value nobody here read.
 */
export function changedElsewhere(edit: {
  changes: GenerationSegmentChanges;
  /** The row as it was when the change was made. */
  item: Partial<GenerationSegment>;
  /** The newest row that the page knows. */
  current: Partial<GenerationSegment>;
  /** An earlier refused change that goes along with this one. */
  earlier?: RefusedEdit;
  /** What the last save of this page stored. */
  own?: Partial<GenerationSegment>;
}): string {
  const wanted: Values = edit.changes;
  const current: Values = edit.current;
  const refused = edit.earlier ? touched(edit.earlier.changes) : [];
  const field = touched(wanted).find((name) => {
    if (name in wanted && same(current[name], wanted[name])) return false;
    if (refused.includes(name))
      return !same(current[name], (edit.earlier!.seen as Values)[name]);
    return (
      !same(current[name], (edit.item as Values)[name]) &&
      !(edit.own && same(current[name], (edit.own as Values)[name]))
    );
  });
  if (!field) return '';
  const value = current[field];
  const now =
    typeof value === 'string'
      ? ` It now reads “${value.length > 120 ? `${value.slice(0, 120)}…` : value}”.`
      : '';
  return `It was changed elsewhere in the meantime.${now} Try again to replace that with your change.`;
}
