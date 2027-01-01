import type { TtsService } from './api-models';

export function serviceIdentity(value: unknown) {
  const normalized = String(value ?? '')
    .trim()
    .toLowerCase()
    .replace(/[-\s]/g, '_');
  const aliases: Record<string, string> = {
    qwen: 'kobold_qwen',
    qwen3: 'kobold_qwen',
    qwen3_tts: 'kobold_qwen',
    kobold_qwen3: 'kobold_qwen',
    'audio.cpp': 'audio_cpp',
    audiocpp: 'audio_cpp'
  };
  return aliases[normalized] ?? normalized;
}

export function serviceMatches(service: TtsService, value: unknown): boolean {
  const selected = serviceIdentity(value);
  return [service.id, service.name].some(
    (item) => serviceIdentity(item) === selected
  );
}

/**
 * The model and voice that speak for a project that names no model: what the
 * server settled for it, where that model is installed, or the service's
 * default. An empty voice leaves the choice to the model.
 */
export function unnamedSpeech(
  service: TtsService | null | undefined,
  settings: { [key: string]: unknown } | null | undefined
): { model: string; voice: string } {
  const route =
    service?.adapter === 'audio_cpp'
      ? (settings?.tts_route as Record<string, unknown> | undefined)
      : undefined;
  const settled = String(route?.model ?? '');
  return service &&
    settled &&
    serviceMatches(service, route?.service) &&
    service.models?.includes(settled)
    ? { model: settled, voice: String(route?.voice ?? '') }
    : { model: String(service?.default_model ?? ''), voice: '' };
}

/** Unchecked connections can be selected; execution validates them on the server. */
export function ttsServiceUsable(service: TtsService | undefined): boolean {
  return Boolean(service && service.available !== false);
}

export function selectableTtsServices(
  services: TtsService[],
  current: unknown,
  includeCompatibility = false
): TtsService[] {
  return services.filter(
    (service) =>
      service.catalogue_role !== 'compatibility' ||
      serviceMatches(service, current) ||
      includeCompatibility
  );
}

export function preferredTtsService(
  services: TtsService[]
): TtsService | undefined {
  return services.find(
    (service) =>
      service.available === true && service.catalogue_role !== 'compatibility'
  );
}

/**
 * Whether this model refuses a saved voice until its newest sample has a
 * reviewed transcript. All audio.cpp models share one link to the voice and
 * each has its own rule; elsewhere the rule belongs to the service.
 */
export function needsReviewedTranscript(
  service: TtsService | undefined,
  model: string
): boolean {
  if (service?.adapter !== 'audio_cpp')
    return service?.voice_reference_text === 'required';
  return (
    service.model_catalog?.find((item) => item.id === model)?.reference_text ===
    'required_with_reference'
  );
}

export function hasPrebuiltVoices(service: TtsService | undefined): boolean {
  if (!service) return false;
  return Boolean(
    service.supports_prebuilt_voices ||
    (!service.supports_voice_cloning &&
      (service.voices?.length ||
        Object.values(service.voice_catalogues ?? {}).some(
          (voices) => voices.length
        )))
  );
}
