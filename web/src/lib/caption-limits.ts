import type { CaptionLimits } from './api-models';

type Caption = { start_ms: number; end_ms: number; text: string };

export type CaptionProblem = {
  /** Characters a second, when more than people can read. */
  speed?: number;
  /** The text needs more room than the lines give. */
  tooLong?: true;
  /** It is gone before it can be seen. */
  tooShort?: true;
  /** One of its own lines is too long, or there are too many of them. */
  badLines?: true;
};

const CJK =
  /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]/u;
// Half-width kana take half the room; full-width signs a whole one.
const WIDE =
  /(?![\u02ea\u02eb\uff61-\uffdc\p{Regional_Indicator}])[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}\p{Script=Bopomofo}\p{Emoji_Presentation}\u3000-\u30ff\uff01-\uff60\uffe0-\uffe6]/u;
const HANGUL = /\p{Script=Hangul}/u;
const UNSPACED = /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}]/u;
const CJK_PUNCTUATION =
  /[、。，．！？：；（）［］｛｝「」『』【】〈〉《》〔〕]/u;
// Words such as 'I or 't, which open with an apostrophe.
const APOSTROPHE_WORD = /^['’]\p{L}/u;
const INVISIBLE = /^[\p{M}\p{Cf}]+$/u;

let graphemes: Intl.Segmenter | undefined;

/** Whether letters count as half or whole widths, as Chinese, Japanese and Korean do. */
export const hasWideLetters = (text: string) => CJK.test(text);

/** As the export counts: a letter with its accents is one character. */
export function characterCount(text: string, wide = hasWideLetters(text)) {
  if (/^\p{ASCII}*$/u.test(text)) return text.length * (wide ? 0.5 : 1);
  graphemes ??= new Intl.Segmenter(undefined, { granularity: 'grapheme' });
  let count = 0;
  for (const { segment } of graphemes.segment(text)) {
    if (!wide) count += 1;
    else if (!INVISIBLE.test(segment)) count += WIDE.test(segment) ? 1 : 0.5;
  }
  return count;
}

const SPACE = /[^\S\u3000]/;

/** An ideographic space belongs to the text and is counted by the export too. */
function withoutOuterSpace(text: string) {
  let start = 0;
  let end = text.length;
  while (start < end && SPACE.test(text[start])) start += 1;
  while (end > start && SPACE.test(text[end - 1])) end -= 1;
  return text.slice(start, end);
}

/** As in the export: Chinese and Japanese take no space at a line break, Korean does. */
function separator(left: string, right: string) {
  const before = [...left.slice(-2)].at(-1)!;
  const seam = before + [...right.slice(0, 2)][0];
  if (seam.includes('\u3000')) return '';
  if (APOSTROPHE_WORD.test(right) && !UNSPACED.test(before + right[1]))
    return ' ';
  if (HANGUL.test(seam)) return ' ';
  return UNSPACED.test(seam) || CJK_PUNCTUATION.test(seam) ? '' : ' ';
}

/** The text without its line breaks, joined as its language writes it. */
export function joinLines(text: string) {
  const parts: string[] = [];
  let previous = '';
  for (const line of text.split('\n')) {
    const words = withoutOuterSpace(line);
    if (!words) continue;
    if (previous) parts.push(separator(previous, words));
    parts.push(words);
    previous = words;
  }
  return parts.join('');
}

function fitsItsLines(text: string, limits: CaptionLimits) {
  const lines = text.split('\n').map(withoutOuterSpace).filter(Boolean);
  // One line without a break of its own is divided when it is saved.
  if (lines.length < 2) return true;
  const wide = limits.wide_characters || CJK.test(text);
  return (
    lines.length <= limits.max_lines &&
    lines.every(
      (line) => characterCount(line, wide) <= limits.max_chars_per_line
    )
  );
}

/**
 * Which captions are over the limits, by their place in the list. Line breaks
 * count only where the export keeps them (`exact`); otherwise it lays the
 * lines out itself.
 */
export function findCaptionProblems(
  captions: readonly Caption[],
  limits: CaptionLimits | undefined,
  exact = false
) {
  const problems = new Map<number, CaptionProblem>();
  if (!limits) return problems;
  for (const [index, caption] of captions.entries()) {
    const text = joinLines(caption.text).replace(/[^\S\u3000]+/g, ' ');
    const duration = caption.end_ms - caption.start_ms;
    if (!text || !(duration > 0)) continue;
    const count = characterCount(
      text,
      limits.wide_characters || CJK.test(text)
    );
    const speed = (count * 1000) / duration;
    const problem: CaptionProblem = {};
    if (speed > limits.max_chars_per_second) problem.speed = speed;
    if (count > limits.max_chars_per_line * limits.max_lines)
      problem.tooLong = true;
    else if (exact && !fitsItsLines(caption.text, limits))
      problem.badLines = true;
    if (duration < limits.min_duration_ms) problem.tooShort = true;
    if (Object.keys(problem).length) problems.set(index, problem);
  }
  return problems;
}

export function captionProblemText(
  problem: CaptionProblem,
  limits: CaptionLimits
) {
  const said: string[] = [];
  if (problem.speed)
    said.push(
      `Too fast to read: ${Math.round(problem.speed)} characters a second, at most ${limits.max_chars_per_second}.`
    );
  if (problem.tooLong)
    said.push(
      `Too long for ${limits.max_lines === 1 ? 'one line' : `${limits.max_lines} lines`} of ${limits.max_chars_per_line} characters.`
    );
  if (problem.badLines)
    said.push(
      `Its line breaks do not fit: at most ${limits.max_lines === 1 ? 'one line' : `${limits.max_lines} lines`} of ${limits.max_chars_per_line} characters.`
    );
  if (problem.tooShort)
    said.push(
      `Shown for less than ${(limits.min_duration_ms / 1000).toFixed(1)} seconds.`
    );
  return said.join(' ');
}
