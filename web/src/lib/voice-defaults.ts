import type { TtsService } from './api-models';
import { canonicalLanguageTag, languageMatches } from './language-registry';
import { editedRecord, recordById, saveRecord } from './tts-service-records';
import { serviceMatches } from './tts-provider-policy';
import type { CatalogVoice } from './voice-library-api';

/** A model that can speak with the voice, and its name for it. */
export type DefaultTarget = {
  service: TtsService;
  model: string;
  voice: string;
};

/** The language a voice speaks; empty where nobody has said. */
export const ownLanguage = (voice: CatalogVoice) =>
  canonicalLanguageTag(
    voice.profile.languages[0]?.language || voice.language || ''
  );

/** Every model that is ready to speak with this voice in its language. */
export function defaultTargets(
  voice: CatalogVoice,
  services: readonly TtsService[]
): DefaultTarget[] {
  const language = ownLanguage(voice);
  if (!language) return [];
  return voice.compatibility.flatMap((binding) => {
    const service = services.find((item) =>
      serviceMatches(item, binding.service_id)
    );
    const spoken = binding.supported_languages;
    return service &&
      binding.voice &&
      (binding.prepared ?? binding.ready) &&
      (!spoken.length || spoken.some((code) => languageMatches(code, language)))
      ? [{ service, model: binding.model, voice: binding.voice }]
      : [];
  });
}

/** Whether all of these models have been told to use the voice by default. */
export const isDefaultVoice = (
  records: readonly TtsService[],
  targets: readonly DefaultTarget[],
  language: string
) =>
  targets.length > 0 &&
  targets.every(({ service, model, voice }) =>
    Object.entries(
      recordById(records, service.id)?.default_voices_by_language?.[model] ?? {}
    ).some(
      ([code, used]) =>
        canonicalLanguageTag(code) === language && used === voice
    )
  );

/**
 * The saved services with this voice used by default for the language, or no
 * longer. Defaults for other languages and models stay as they are.
 */
export function withDefaultVoice(
  records: readonly TtsService[],
  targets: readonly DefaultTarget[],
  language: string,
  use: boolean
): TtsService[] {
  let saved = [...records];
  for (const service of new Set(targets.map((target) => target.service))) {
    const record = recordById(saved, service.id);
    if (!record && !use) continue;
    const defaults = { ...record?.default_voices_by_language };
    for (const { model, voice } of targets.filter(
      (target) => target.service === service
    )) {
      const kept = Object.entries(defaults[model] ?? {}).filter(
        ([code, used]) =>
          canonicalLanguageTag(code) !== language || (!use && used !== voice)
      );
      if (use) kept.push([language, voice]);
      if (kept.length) defaults[model] = Object.fromEntries(kept);
      else delete defaults[model];
    }
    saved = saveRecord(
      saved,
      editedRecord(saved, service, { default_voices_by_language: defaults })
    );
  }
  return saved;
}
