import { parseCaptions, type FileCaption } from './caption-file';
import { sessionApi } from './domain-api';
import { passageTime } from './passage-structure';

/** What the file holds: the source text of a language, or its translation. */
export type ImportedText = 'source' | 'translation';

type Listed = { count: number; first_numbers: number[] };

export type CheckedImport = {
  stage: 'correction' | 'transcription' | 'translation';
  body: Parameters<typeof sessionApi.saveSubtitleReview>[2];
  captions: number;
  /** Which captions do not fit, in sentences; none when all do. */
  misfits: string[];
  /** The captions that are there now, which the file replaces. */
  replaces: number;
};

function listed(found: Listed, times: { start_ms: number | null }[]) {
  const named = found.first_numbers.map((number) => {
    const at = times[number - 1]?.start_ms;
    return typeof at === 'number'
      ? `${number} (${passageTime(at)})`
      : `${number}`;
  });
  const more = found.count - named.length;
  return `${named.join(', ')}${more > 0 ? ` and ${more} more` : ''}.`;
}

/** Asks the server what an import would do. Nothing is stored by it. */
export async function checkImport(
  sessionId: string,
  content: string,
  holds: ImportedText
): Promise<CheckedImport> {
  const captions: FileCaption[] = parseCaptions(content, holds === 'source');
  const { items } = await sessionApi.subtitleCatalog(sessionId);
  const sourceStage = items.some(
    (item) => item.stage === 'correction' && item.state === 'current'
  )
    ? 'correction'
    : 'transcription';
  const source = await sessionApi.subtitleStage(sessionId, sourceStage);
  if (holds === 'source') {
    const body = {
      expected_revision: source?.revision ?? 0,
      segments: captions,
      replace_document: true
    };
    await sessionApi.checkSubtitleReview(sessionId, sourceStage, body);
    return {
      stage: sourceStage,
      body,
      captions: captions.length,
      misfits: [],
      replaces: source?.segments.length ?? 0
    };
  }
  const current = items.filter(
    (item) => item.stage === sourceStage && item.state === 'current'
  );
  const original =
    current.find((item) => item.revision_id === source?.revision_id) ??
    current[0];
  if (!original)
    throw new Error(
      'This language has no source text yet. Import the source text first.'
    );
  const translation = await sessionApi.subtitleStage(sessionId, 'translation');
  const body = {
    expected_revision: translation?.revision ?? 0,
    translation_of_artifact_id: original.artifact_id,
    segments: captions
  };
  const { mismatches } = await sessionApi.checkSubtitleReview(
    sessionId,
    'translation',
    body
  );
  const without = mismatches?.captions_without_source;
  const missing = mismatches?.source_captions_without_translation;
  const misfits: string[] = [];
  if (without?.count)
    misfits.push(
      `${
        without.count === 1
          ? '1 caption of the file has no source text at its time'
          : `${without.count} captions of the file have no source text at their time`
      }: ${listed(without, captions)}`
    );
  if (missing?.count)
    misfits.push(
      `${
        missing.count === 1
          ? '1 caption of the source text has no translation in the file'
          : `${missing.count} captions of the source text have no translation in the file`
      }: ${listed(
        missing,
        original.revision_id === source?.revision_id ? source.segments : []
      )}`
    );
  return {
    stage: 'translation',
    body,
    captions: captions.length,
    misfits,
    replaces: translation?.segments.length ?? 0
  };
}
