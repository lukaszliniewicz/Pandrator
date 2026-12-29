// Pandrator keeps one key each for these, for speech and for language models.
const SHARED: Record<string, { name: string; host: string }> = {
  openai: { name: 'OpenAI', host: 'api.openai.com' },
  gemini: { name: 'Google Gemini', host: 'googleapis.com' },
  vertex_ai: { name: 'Google Vertex AI', host: 'googleapis.com' }
};

/** What to say beside a key that is used in two places; empty for any other. */
export function sharedKeyNote(
  kind: string,
  address: string | undefined,
  ownServer = false
): string {
  const shared = SHARED[kind.trim().toLowerCase()];
  if (!shared || ownServer) return '';
  if (address?.trim()) {
    try {
      const host = new URL(address.trim()).hostname.toLowerCase();
      if (host !== shared.host && !host.endsWith(`.${shared.host}`)) return '';
    } catch {
      return '';
    }
  }
  return `There is one key for ${shared.name}: a change here also counts for ${shared.name}'s speech and language models elsewhere in Pandrator.`;
}
