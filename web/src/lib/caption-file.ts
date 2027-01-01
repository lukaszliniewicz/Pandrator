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
const VTT_VOICE = /^<v(?:\.[^\s>]+)?\s+([^>]+)>(.*?)(?:<\/v>([ \t]*))?$/s;
const SRT_SPEAKER = /^\[([^\]]+)\]:\s*(.*)$/s;
const VTT_BLOCKS = ['WEBVTT', 'NOTE', 'STYLE', 'REGION'];

const withoutEmptyEnds = (text: string) => text.replace(/^\n+|\n+$/g, '');
const milliseconds = (parts: (string | undefined)[]) => {
  const [hours, minutes, seconds, rest] = parts.map((part) =>
    Number(part ?? 0)
  );
  return hours * 3_600_000 + minutes * 60_000 + seconds * 1000 + rest;
};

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
    const voice = webvtt ? VTT_VOICE.exec(text) : null;
    const labelled =
      !webvtt && speakerLabels ? SRT_SPEAKER.exec(text.trim()) : null;
    if (voice) {
      speaker = voice[1].trim();
      text = withoutEmptyEnds(voice[2] + (voice[3] ?? ''));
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
