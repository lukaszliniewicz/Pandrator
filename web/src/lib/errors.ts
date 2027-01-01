/** Convert an unknown caught value to the message shown in frontend UI. */
export function errorMessage(caught: unknown): string {
  if (isNoAnswer(caught))
    return 'Pandrator is not answering. Check that it is running, then try again.';
  if (!(caught instanceof Error)) return String(caught);
  // The server's log has the same number beside what went wrong.
  if (
    'code' in caught &&
    caught.code === 'internal_error' &&
    'requestId' in caught &&
    caught.requestId
  )
    return `${caught.message} Reference: ${String(caught.requestId)}`;
  return caught.message;
}

/**
 * For an answer the server should never give. The person reads one sentence,
 * the console keeps what was wrong.
 */
export function impossibleAnswer(detail: string): Error {
  console.error(`Pandrator: ${detail}`);
  return new Error('Something went wrong. Reload the page and try again.');
}

/** What fetch says in Chromium, Firefox and Safari when nothing answers. */
const NO_ANSWER =
  /^(Failed to fetch|NetworkError when attempting to fetch|Load failed|The network connection was lost)/;

/** What the same three say when a part of the page cannot be loaded. */
const MISSING_PART =
  /dynamically imported module|Importing a module script failed|Unable to preload CSS/i;

export function isMissingPart(caught: unknown): boolean {
  return caught instanceof Error && MISSING_PART.test(caught.message);
}

export function isNoAnswer(caught: unknown): boolean {
  return (
    caught instanceof TypeError &&
    NO_ANSWER.test(caught.message) &&
    !isMissingPart(caught)
  );
}

/** Somebody else changed it in the meantime, so what is shown here is old. */
export function isConflict(caught: unknown): boolean {
  return caught instanceof Error && 'status' in caught && caught.status === 409;
}

/** The start was refused because nothing says which speech model to use. */
export function needsVoiceChoice(caught: unknown): boolean {
  return (
    caught instanceof Error &&
    'code' in caught &&
    caught.code === 'speech_voice_not_chosen'
  );
}

/**
 * The start was refused because the narration blocks were edited or reviewed
 * and the settings that cut them have changed since: the names of those
 * settings, or null for any other refusal.
 */
export function outdatedBlockSettings(caught: unknown): string[] | null {
  if (
    !(caught instanceof Error) ||
    !('code' in caught) ||
    caught.code !== 'speech_plan_settings_changed'
  )
    return null;
  const details = 'details' in caught ? caught.details : null;
  const changed =
    details && typeof details === 'object' && 'changed_settings' in details
      ? details.changed_settings
      : null;
  return Array.isArray(changed) ? changed.map(String) : [];
}

export type VoiceQuestion = {
  route: { service?: string; model?: string; voice?: string };
  language: string;
};

/**
 * The start waits for an answer: the voice was only taken over from the
 * defaults, and nobody knows whether it speaks the language of the dub.
 */
export function voiceToConfirm(caught: unknown): VoiceQuestion | null {
  if (
    !(caught instanceof Error) ||
    !('code' in caught) ||
    caught.code !== 'speech_voice_not_confirmed' ||
    !('details' in caught)
  )
    return null;
  return caught.details as VoiceQuestion;
}
