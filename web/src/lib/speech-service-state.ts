import { apiTimestamp } from './run-metrics';
import type { TtsService } from './api-models';

export type SpeechServiceState = {
  kind: 'key' | 'failed' | 'connected' | 'untested';
  /** When the service last answered; empty when it has not. */
  checkedAt: string;
  reason: string;
};

/** What is known about a service: only an answer of its own counts as connected. */
export function speechServiceState(service: TtsService): SpeechServiceState {
  const known = (
    kind: SpeechServiceState['kind'],
    reason = '',
    checkedAt = ''
  ) => ({ kind, reason, checkedAt });
  if (service.credential_required && !service.credential_configured)
    return known('key');
  const observed = service.catalogue;
  if (observed?.error) return known('failed', observed.error);
  if (service.online === false)
    return known('failed', service.availability_reason ?? '');
  if (observed?.complete && observed.checked_at)
    return known('connected', '', observed.checked_at);
  if (service.online && service.health_checked_at)
    return known('connected', '', service.health_checked_at);
  return known('untested');
}

/** "14:05" today, with the date before that. */
export function checkedLabel(checkedAt: string, now = new Date()): string {
  const time = new Date(apiTimestamp(checkedAt));
  if (Number.isNaN(time.getTime())) return '';
  const clock = time.toLocaleTimeString([], {
    hour: '2-digit',
    minute: '2-digit'
  });
  return time.toDateString() === now.toDateString()
    ? clock
    : `${time.toLocaleDateString()}, ${clock}`;
}

/**
 * The services as read again, each with the answer it gave before where the
 * server has forgotten it meanwhile. A changed address or key starts afresh.
 */
export function withEarlierAnswers(
  services: TtsService[],
  earlier: readonly TtsService[]
): TtsService[] {
  return services.map((service) => {
    const known = earlier.find((item) => item.id === service.id);
    if (
      !known ||
      service.online != null ||
      service.catalogue?.checked_at ||
      known.api_base !== service.api_base ||
      known.credential_configured !== service.credential_configured ||
      known.credential_source !== service.credential_source ||
      known.credential_reference !== service.credential_reference
    )
      return service;
    return {
      ...service,
      online: known.online,
      available: known.available,
      availability_reason: known.availability_reason,
      health_checked_at: known.health_checked_at,
      catalogue: known.catalogue
    };
  });
}
