/**
 * Reads a file of captions the way the import for assistants does: every caption as it
 * stands, or the number of the one that cannot be read. Nothing is repaired.
 */

export type FileCaption = {
  start_ms: number;
  end_ms: number;
  text: string;
  speaker: string | null;
};

const LIMIT = 20 * 1024 * 1024;
const TIMING =
  /^\s*(?:(\d{1,3}):)?([0-5]\d):([0-5]\d)[,.](\d{3})\s*-->\s*(?:(\d{1,3}):)?([0-5]\d):([0-5]\d)[,.](\d{3})(?:\s.*)?$/;
// What the program takes out of WebVTT when it reads a file itself
// (clean_caption_markup): voice and styling tags and times, not italic, bold or
// underline, and not angle brackets that are no WebVTT tag.
const VTT_RUBY_READING = /<rt(?:\.[^<>]*)?>.*?(?:<\/rt>|(?=<\/ruby>)|$)/gis;
const VTT_VOICE = /<v(?:\.[^\s<>]+)?\s([^<>]+)>/i;
const VTT_MARKUP =
  /<(?:(?:\d{2,}:)?\d{2}:\d{2}[.,]\d{1,3}>|\/?([A-Za-z][\w-]*)(?:(?=[\s./>])[^<>]*)>)/g;
const VTT_TAGS = /^(?:b|br|c|font|i|lang|rt|ruby|s|span|strike|u|v)$/;
const VTT_KEPT = /^(?:b|i|u)$/;
const NAMED: Record<string, string> = {
  amp: '&',
  lt: '<',
  gt: '>',
  quot: '"',
  apos: "'",
  nbsp: '\u00a0',
  lrm: '\u200e',
  rlm: '\u200f'
};
const SRT_SPEAKER = /^\[([^\]]+)\]:\s*(.*)$/s;
const VTT_BLOCKS = ['WEBVTT', 'NOTE', 'STYLE', 'REGION'];

/** Looks from each end once: a pattern for this takes far longer on long runs. */
function withoutEmptyEnds(text: string) {
  let start = 0;
  let end = text.length;
  while (start < end && text[start] === '\n') start += 1;
  while (end > start && text[end - 1] === '\n') end -= 1;
  return text.slice(start, end);
}
const milliseconds = (parts: (string | undefined)[]) => {
  const [hours, minutes, seconds, rest] = parts.map((part) =>
    Number(part ?? 0)
  );
  return hours * 3_600_000 + minutes * 60_000 + seconds * 1000 + rest;
};

const letters = (text: string) =>
  text.replace(/&(#\d+|#x[\da-f]+|[a-z]+);/gi, (entity, name: string) => {
    if (name[0] !== '#')
      return Object.hasOwn(NAMED, name) ? NAMED[name] : entity;
    const code = Number(`0${name.slice(1)}`);
    return code <= 0x10ffff ? String.fromCodePoint(code) : entity;
  });

function cleanVtt(payload: string) {
  const spoken = payload.replace(VTT_RUBY_READING, '');
  const speaker = VTT_VOICE.exec(spoken)?.[1].trim() ?? null;
  const text = spoken.replace(VTT_MARKUP, (tag, name?: string) => {
    if (!name) return '';
    const known = name.toLowerCase();
    if (VTT_KEPT.test(known))
      return tag[1] === '/' ? `</${known}>` : `<${known}>`;
    if (known === 'br') return '\n';
    return VTT_TAGS.test(known) ? '' : tag;
  });
  return { speaker, text: letters(text) };
}

export async function readCaptionFile(file: File) {
  if (file.size > LIMIT)
    throw new Error('Subtitle files must be 20 MB or smaller.');
  try {
    return new TextDecoder('utf-8', { fatal: true }).decode(
      await file.arrayBuffer()
    );
  } catch (caught) {
    if (!(caught instanceof TypeError)) throw caught;
    throw new Error('Save the subtitle file as UTF-8 and import it again.', {
      cause: caught
    });
  }
}

export function parseCaptions(
  content: string,
  speakerLabels = false
): FileCaption[] {
  const normalized = content.replaceAll('\uFEFF', '').replace(/\r\n?/g, '\n');
  const webvtt = normalized.trimStart().startsWith('WEBVTT');
  const captions: FileCaption[] = [];
  for (const block of withoutEmptyEnds(normalized).split(/\n[ \t]*\n+/)) {
    const lines = withoutEmptyEnds(block).split('\n');
    const first = lines[0].trim().split(/\s+/)[0];
    if (webvtt && VTT_BLOCKS.includes(first)) {
      if (first === 'WEBVTT' && lines.some((line) => TIMING.test(line)))
        throw new Error(
          'Put an empty line between WEBVTT and the first caption, and import the file again.'
        );
      continue;
    }
    if (!block.trim()) continue;
    const number = captions.length + 1;
    const timing = lines.findIndex((line) => line.includes('-->'));
    const match = timing < 0 ? null : TIMING.exec(lines[timing]);
    if (!match)
      throw new Error(
        `Caption ${number} has no readable timing line. Look for an empty line inside caption ${Math.max(1, number - 1)}, or a mistyped time.`
      );
    // One line may stand before the times: the number or name of the caption.
    if (timing > 1)
      throw new Error(
        `Caption ${number} has text before its timing line. Look for an empty line inside caption ${Math.max(1, number - 1)}.`
      );
    const start_ms = milliseconds(match.slice(1, 5));
    const end_ms = milliseconds(match.slice(5, 9));
    if (end_ms <= start_ms)
      throw new Error(
        `Caption ${number} does not end after it starts. Correct its times in the file and import it again.`
      );
    const body = lines.slice(timing + 1);
    if (body.some((line) => TIMING.test(line)))
      throw new Error(
        `Caption ${number} has a second timing line. Put an empty line between the two captions and import the file again.`
      );
    let text = withoutEmptyEnds(body.join('\n'));
    let speaker: string | null = null;
    const labelled =
      !webvtt && speakerLabels ? SRT_SPEAKER.exec(text.trim()) : null;
    if (webvtt) {
      const cleaned = cleanVtt(text);
      speaker = cleaned.speaker;
      text = withoutEmptyEnds(cleaned.text);
    } else if (labelled) {
      speaker = labelled[1].trim();
      text = labelled[2].trim();
    }
    if (!text.trim())
      throw new Error(
        `Caption ${number} has no text. Add its text or remove it from the file.`
      );
    captions.push({ start_ms, end_ms, text, speaker });
  }
  if (!captions.length)
    throw new Error('Could not read any captions from this file.');
  return captions;
}
