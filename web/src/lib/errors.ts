/** Convert an unknown caught value to the message shown in frontend UI. */
export function errorMessage(caught: unknown): string {
  return caught instanceof Error ? caught.message : String(caught);
}

/** The start was refused because nothing says which speech model to use. */
export function needsVoiceChoice(caught: unknown): boolean {
  return (
    caught instanceof Error &&
    'code' in caught &&
    caught.code === 'speech_voice_not_chosen'
  );
}
