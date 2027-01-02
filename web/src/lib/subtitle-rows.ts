import type { SubtitleSegment } from './api-models';
import { characterCount, hasWideLetters, joinLines } from './caption-limits';

/** Where one subtitle can be divided, and when the second half begins. */
export type SplitPlace = {
  id: string;
  /** Counted in UTF-16 units of the text, as JavaScript slices it. */
  offset: number;
  left_end_ms: number;
  right_start_ms: number;
};

/** The rows of the saved version that this one was made from. */
export function originIds(segment: SubtitleSegment) {
  return segment.id ? [segment.id] : (segment.origin_ids ?? []);
}

const MIN_HALF_MS = 100;
const OPENING = /[("'“‘«‹„‚¿¡[{「『（【《〈]*$/u;

/**
 * Every place between two words, with a time worked out from the share of the
 * letters: for texts whose words have no times, a translation for one.
 */
export function splitPlaces(
  segment: Pick<SubtitleSegment, 'text' | 'start_ms' | 'end_ms'>
): SplitPlace[] {
  const { text, start_ms, end_ms } = segment;
  const length = end_ms - start_ms;
  const wide = hasWideLetters(text);
  const whole = characterCount(text, wide);
  if (!(length >= 2 * MIN_HALF_MS) || !whole) return [];
  const places: SplitPlace[] = [];
  const words = new Intl.Segmenter(undefined, { granularity: 'word' });
  for (const { index, isWordLike } of words.segment(text)) {
    if (!isWordLike) continue;
    // A bracket or quotation mark goes with the word it opens.
    const offset = index - text.slice(0, index).match(OPENING)![0].length;
    const left = text.slice(0, offset).trim();
    if (!left || places.at(-1)?.offset === offset) continue;
    const share = characterCount(left, wide) / whole;
    const at = Math.round(start_ms + length * share);
    const time = Math.min(
      Math.max(at, start_ms + MIN_HALF_MS),
      end_ms - MIN_HALF_MS
    );
    places.push({
      id: `share-${offset}`,
      offset,
      left_end_ms: time,
      right_start_ms: time
    });
  }
  return places;
}

/**
 * Where a place that the server names stands in the text of the row. The server
 * counts words, or letters of the text without its line breaks.
 */
export function offsetInRow(
  text: string,
  place: { after_word: number; text_offset_utf16?: number }
) {
  if (place.text_offset_utf16 === undefined)
    return [...text.matchAll(/\S+/g)][place.after_word]?.index;
  const flat = joinLines(text);
  let at = 0;
  for (let position = 0; position < place.text_offset_utf16; position += 1) {
    // A line break stands for a space, or together with those around it for nothing.
    if (flat[position] !== ' ')
      while (/\s/.test(text[at] ?? '') && text[at] !== flat[position]) at += 1;
    at += 1;
  }
  return at;
}

/**
 * Two rows as one. Its lines are divided anew when it is saved. Halves of one
 * saved text get back what stood between them, which in Thai can be nothing.
 */
export function joinedText(left: string, right: string, saved = '') {
  const apart = joinLines(`${left}\n${right}`);
  const together = joinLines(left) + joinLines(right);
  const whole = joinLines(saved);
  // "in to" stays two words, also where the same sentence has an "into".
  return !whole.includes(apart) && whole.includes(together) ? together : apart;
}
