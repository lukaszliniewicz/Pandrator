/** Convert an unknown caught value to the message shown in frontend UI. */
export function errorMessage(caught: unknown): string {
  if (caught instanceof TypeError && NO_ANSWER.test(caught.message))
    return 'Pandrator is not answering. Check that it is running, then try again.';
  return caught instanceof Error ? caught.message : String(caught);
}

/** What fetch says in Chromium, Firefox and Safari when nothing answers. */
const NO_ANSWER =
  /^(Failed to fetch|NetworkError when attempting to fetch|Load failed|The network connection was lost)/;

/** The start was refused because nothing says which speech model to use. */
export function needsVoiceChoice(caught: unknown): boolean {
  return (
    caught instanceof Error &&
    'code' in caught &&
    caught.code === 'speech_voice_not_chosen'
  );
}
