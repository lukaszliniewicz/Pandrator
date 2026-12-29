import type { TtsDiscovery, TtsService } from './api-models';
import { withChanges } from './service-changes';

// Saved speech services are told apart by their id alone. Several services use
// one address by default (XTTS, VoxCPM and FishS2 all use 127.0.0.1:8020), so
// an address never picks a record: saving, using a profile, switching a
// connection or removing one service leaves every other saved record and its
// stored key alone.

type Identified = { id: string };

// An id from a name.
const slug = (value: string) =>
  value
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '_')
    .replace(/^_|_$/g, '');

function recordIdFor(
  candidate: Partial<TtsService>,
  existing: Partial<TtsService> = {}
): string {
  return (
    existing.id ?? candidate.id ?? (slug(candidate.name ?? '') || 'service')
  );
}

// What a profile or an answering server says about voice cloning. The server
// reads it from the saved record, so the first save has to carry it; a value
// saved before wins.
const cloning = (candidate: Partial<TtsService>): Partial<TtsService> => ({
  supports_voice_cloning: candidate.supports_voice_cloning,
  voice_reference_text: candidate.voice_reference_text,
  supports_voice_deletion: candidate.supports_voice_deletion
});

function recordFrom(
  candidate: Partial<TtsService>,
  existing: Partial<TtsService> = {}
): TtsService {
  const id = recordIdFor(candidate, existing);
  return {
    ...existing,
    id,
    name: candidate.name ?? existing.name ?? id,
    kind: candidate.kind,
    api_base: candidate.api_base,
    provider: candidate.provider,
    adapter: candidate.adapter,
    profile_id: candidate.profile_id ?? existing.profile_id,
    speech_path: candidate.speech_path,
    models_path: candidate.models_path,
    voices_path: candidate.voices_path,
    request_fields: candidate.request_fields,
    request_defaults: candidate.request_defaults,
    connection_mode:
      candidate.connection_mode ?? existing.connection_mode ?? 'external',
    managed_service_id:
      candidate.managed_service_id ?? existing.managed_service_id,
    manager_available: candidate.manager_available,
    manager_component_id: candidate.manager_component_id,
    manager_component_state: candidate.manager_component_state,
    manager_supported_actions: candidate.manager_supported_actions,
    manager_endpoint_read_only: candidate.manager_endpoint_read_only,
    manager_service: candidate.manager_service,
    auth_mode: candidate.auth_mode ?? existing.auth_mode,
    vertex_project: candidate.vertex_project ?? existing.vertex_project,
    vertex_location: candidate.vertex_location ?? existing.vertex_location,
    models: candidate.models ?? [],
    voices: candidate.voices ?? [],
    default_model: candidate.default_model,
    default_voice: candidate.default_voice,
    voice_catalogues:
      candidate.voice_catalogues ?? existing.voice_catalogues ?? {},
    voice_metadata: candidate.voice_metadata ?? existing.voice_metadata ?? {},
    model_catalog: candidate.model_catalog ?? existing.model_catalog ?? [],
    default_voices: candidate.default_voices ?? existing.default_voices ?? {},
    default_voices_by_language:
      candidate.default_voices_by_language ??
      existing.default_voices_by_language ??
      {},
    settings: candidate.settings ?? existing.settings ?? {},
    generation_prompt_models:
      candidate.generation_prompt_models ??
      existing.generation_prompt_models ??
      [],
    model_voice_modes:
      candidate.model_voice_modes ?? existing.model_voice_modes ?? {},
    pricing: candidate.pricing ?? existing.pricing,
    supports_prebuilt_voices: candidate.supports_prebuilt_voices,
    credential_required:
      candidate.credential_required ?? existing.credential_required ?? false,
    secret_ref: existing.secret_ref ?? candidate.secret_ref,
    api_key_env: candidate.api_key_env ?? existing.api_key_env,
    credential_configured:
      candidate.credential_configured ??
      existing.credential_configured ??
      false,
    credential_source:
      candidate.credential_source ?? existing.credential_source ?? 'none',
    credential_backend:
      candidate.credential_backend ?? existing.credential_backend,
    credential_reference:
      candidate.credential_reference ?? existing.credential_reference
  };
}

// The rule by which the server tells saved services apart.
const ownerKey = (id: string) => id.trim().toLowerCase().replaceAll('-', '_');

// The catalogue writes every id with hyphens, so an id from there may only
// resemble the saved one. An id that is the same comes first.
export function recordById<T extends Identified>(
  records: readonly T[],
  id: string | undefined
): T | undefined {
  if (!id) return undefined;
  return (
    records.find((record) => ownerKey(record.id) === ownerKey(id)) ??
    records.find((record) => slug(record.id) === slug(id))
  );
}

export function saveRecord<T extends Identified>(
  records: readonly T[],
  record: T
): T[] {
  return [
    ...records.filter((item) => ownerKey(item.id) !== ownerKey(record.id)),
    record
  ];
}

export function removeRecord<T extends Identified>(
  records: readonly T[],
  id: string
): T[] {
  const removed = recordById(records, id);
  return removed
    ? records.filter((item) => ownerKey(item.id) !== ownerKey(removed.id))
    : [...records];
}

// The profile is saved under its own id. Using it again starts from the profile
// and keeps nothing of the saved record but where its key is.
export function profileRecord(
  records: readonly TtsService[],
  profile: TtsService
): TtsService {
  const existing = recordById(records, profile.id);
  return recordFrom(profile, {
    ...cloning(profile),
    id: existing?.id ?? profile.id,
    secret_ref: existing?.secret_ref,
    api_key_env: existing?.api_key_env,
    credential_configured: existing?.credential_configured,
    credential_source: existing?.credential_source
  });
}

/**
 * The saved record with what was changed in its settings. What the catalogue
 * says about the service is not sent back: saved, it would outlive its release.
 */
export function editedRecord(
  records: readonly TtsService[],
  service: TtsService,
  changes: Partial<TtsService>
): TtsService {
  const saved: TtsService = recordById(records, service.id) ?? {
    id: service.id,
    name: service.name,
    kind: service.kind,
    provider: service.provider,
    adapter: service.adapter,
    api_base: service.api_base,
    connection_mode: service.connection_mode ?? 'external'
  };
  // The server takes saved settings as a whole, so the first ones are complete.
  const base = changes.settings
    ? { ...saved, settings: saved.settings ?? service.settings }
    : saved;
  return withChanges<TtsService>(base, changes);
}

// The record that a switch between external and managed-local writes for one
// service. Its address stays with the service it was saved for.
export function connectionModeRecord(
  records: readonly TtsService[],
  service: TtsService,
  mode: 'external' | 'managed_local'
): TtsService {
  const existing: Partial<TtsService> = recordById(records, service.id) ?? {
    id: service.id,
    name: service.name,
    api_base: service.api_base
  };
  const record = recordFrom(service, existing);
  if (existing.api_base) record.api_base = existing.api_base;
  delete record.manager_available;
  delete record.manager_component_id;
  delete record.manager_component_state;
  delete record.manager_supported_actions;
  delete record.manager_endpoint_read_only;
  delete record.manager_service;
  record.connection_mode = mode;
  if (mode === 'managed_local')
    record.managed_service_id = service.managed_service_id;
  else delete record.managed_service_id;
  return record;
}

const address = (value: string | undefined) =>
  String(value ?? '')
    .trim()
    .replace(/\/+$/, '');
const place = (discovered: TtsDiscovery) =>
  address(discovered.api_base).replace(/^[a-z]+:\/\//i, '');

// The id of a server whose name another one has already: with its address. A
// number would not do, since "voxcpm-2" is another name of VoxCPM.
const idWithPlace = (discovered: TtsDiscovery) =>
  `${slug(recordIdFor(discovered))}_${slug(place(discovered))}`;

// The saved record a discovered endpoint would replace: the same service at
// the same address. The name comes from the server that answered, so it does
// not show that a saved key was entered for this server.
export function replacedDiscoveryRecord(
  records: readonly TtsService[],
  discovered: TtsDiscovery
): TtsService | undefined {
  const id = slug(recordIdFor(discovered));
  const own = idWithPlace(discovered);
  return records.find(
    (record) =>
      address(record.api_base) === address(discovered.api_base) &&
      (slug(record.id) === id ||
        (slug(record.id).startsWith(own) &&
          /^(_new)*$/.test(slug(record.id).slice(own.length))))
  );
}

// A server at another address is a service of its own, told apart by its
// address where the name is taken.
export function discoveredRecordFrom(
  records: readonly TtsService[],
  discovered: TtsDiscovery
): TtsService {
  const replaced = replacedDiscoveryRecord(records, discovered);
  if (replaced)
    return recordFrom(
      { ...discovered, name: replaced.name },
      { ...cloning(discovered), ...replaced }
    );
  if (!recordById(records, recordIdFor(discovered)))
    return recordFrom(discovered, cloning(discovered));
  let id = idWithPlace(discovered);
  while (recordById(records, id)) id += '_new';
  return recordFrom(
    { ...discovered, name: `${discovered.name ?? id} (${place(discovered)})` },
    { ...cloning(discovered), id }
  );
}
