import type { SessionRecord, SourceAsset } from './api-models';

export type ProjectKind = SessionRecord['workflow_kind'];

const endsWith = (extensions: string) =>
  new RegExp(`\\.(?:${extensions})$`, 'i');
const VIDEO = endsWith('mp4|mkv|mov|avi|webm|m4v|mpeg|mpg');
const AUDIO = endsWith('wav|mp3|flac|m4a|aac|ogg|opus|wma');
const CAPTIONS = endsWith('srt|vtt');
const OTHER_CAPTIONS = endsWith('ass|ssa');
const DOCUMENT = endsWith('txt|md|pdf|epub|docx|mobi');

/** The name of a library entry with its type, which its title may leave out. */
export function libraryFilename(
  source: Pick<SourceAsset, 'display_name' | 'kind'>
) {
  const name = source.display_name ?? '';
  return [VIDEO, AUDIO, CAPTIONS, OTHER_CAPTIONS, DOCUMENT].some((type) =>
    type.test(name)
  )
    ? name
    : `${name}.${String(source.kind ?? '').replace(/^\./, '')}`;
}

/** Subtitles that a project can use without a transcription. */
export const bringsCaptions = (filename: string) => CAPTIONS.test(filename);

/** Pasted text is saved as what it is: captions with their times, or text. */
export function pastedExtension(text: string): '.srt' | '.vtt' | '.txt' {
  const start = text.replace(/^\uFEFF/, '').trimStart();
  if (/^WEBVTT(?:\s|$)/.test(start)) return '.vtt';
  const cue = /^(?:\d+\s*\r?\n)?\s*(?:\d{1,2}:)?\d{1,2}:\d{2}[,.]\d{1,3}\s*-->/;
  return cue.test(start) ? '.srt' : '.txt';
}

const PASTED_TYPES = {
  '.srt': 'application/x-subrip',
  '.vtt': 'text/vtt',
  '.txt': 'text/plain'
};

export function pastedFile(text: string, name: string) {
  const extension = pastedExtension(text);
  return new File([text.trim()], `${name}${extension}`, {
    type: PASTED_TYPES[extension]
  });
}

/**
 * Why a project of this kind has no use for a file, and the kind that has.
 * Nothing for a file it can use, or one that is not known here.
 */
export function sourceMisfit(
  kind: ProjectKind,
  filename: string
): { message: string; instead?: 'audiobook' | 'voiceover' } | null {
  if (OTHER_CAPTIONS.test(filename))
    return {
      message:
        'Pandrator reads subtitles in the SRT and WebVTT formats. Save this file as one of them first.'
    };
  if (kind === 'media_edit')
    return AUDIO.test(filename) ||
      DOCUMENT.test(filename) ||
      CAPTIONS.test(filename)
      ? {
          message:
            'Choose the video to edit here. Its captions have a field of their own.'
        }
      : null;
  if (kind === 'audiobook') {
    if (CAPTIONS.test(filename))
      return {
        message:
          'An audiobook is made from text. Subtitles with their times are read aloud in a voiceover.',
        instead: 'voiceover'
      };
    return AUDIO.test(filename) || VIDEO.test(filename)
      ? {
          message:
            'An audiobook is made from text: a document, an e-book or pasted text. A recording can get a voiceover.',
          instead: 'voiceover'
        }
      : null;
  }
  return DOCUMENT.test(filename)
    ? {
        message: `${kind === 'voiceover' ? 'A voiceover needs' : 'Subtitles need'} a recording, or subtitles with their times (SRT or WebVTT). Text without times is read aloud in an audiobook.`,
        instead: 'audiobook'
      }
    : null;
}
