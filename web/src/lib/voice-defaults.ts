import type { TtsService, TtsSettingsValue } from './api-models';
import { canonicalLanguageTag, languageMatches } from './language-registry';
import { editedRecord, recordById, saveRecord } from './tts-service-records';
import { serviceIdentity, serviceMatches } from './tts-provider-policy';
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

function changedDefaults(
  current: TtsService['default_voices_by_language'],
  targets: readonly DefaultTarget[],
  language: string,
  use: boolean
) {
  const defaults = { ...current };
  for (const { model, voice } of targets) {
    const kept = Object.entries(defaults[model] ?? {}).filter(
      ([code, used]) =>
        canonicalLanguageTag(code) !== language || (!use && used !== voice)
    );
    if (use) kept.push([language, voice]);
    if (kept.length) defaults[model] = Object.fromEntries(kept);
    else delete defaults[model];
  }
  return defaults;
}

/**
 * The saved speech settings with this voice used by default, or no longer. An
 * older installation may also hold defaults in `service_configs`, which the
 * program reads after the others: they are changed with them.
 */
export function withSavedDefaultVoice(
  value: TtsSettingsValue,
  targets: readonly DefaultTarget[],
  language: string,
  use: boolean
): TtsSettingsValue {
  const saved: TtsSettingsValue = {
    ...value,
    provider_configs: withDefaultVoice(
      value.provider_configs ?? [],
      targets,
      language,
      use
    )
  };
  if (Array.isArray(value.service_configs))
    saved.service_configs = (value.service_configs as TtsService[]).map(
      (record) => {
        // By its id; the name of another service may be the same.
        const own = targets.filter(({ service }) =>
          record.id
            ? serviceIdentity(service.id) === serviceIdentity(record.id)
            : serviceMatches(service, record.name)
        );
        return own.length && record.default_voices_by_language
          ? {
              ...record,
              default_voices_by_language: changedDefaults(
                record.default_voices_by_language,
                own,
                language,
                use
              )
            }
          : record;
      }
    );
  return saved;
}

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
    const defaults = changedDefaults(
      record?.default_voices_by_language,
      targets.filter((target) => target.service === service),
      language,
      use
    );
    saved = saveRecord(
      saved,
      editedRecord(saved, service, { default_voices_by_language: defaults })
    );
  }
  return saved;
}
