type Settings = Record<string, unknown>;

/** Absent, empty and "default" all mean: nothing was chosen here. */
const plain = (value: unknown) => {
  if (value === undefined || value === null || value === 'default') return '""';
  const text = JSON.stringify(value);
  return text === '{}' || text === '[]' ? '""' : text;
};

/**
 * The fields that say something else than the values in force (the project's
 * over the workspace's over the program's). Only these are stored for the
 * project, so that it goes on following the defaults in everything else.
 *
 * Fields of one group are stored together as soon as one of them differs: a
 * voice of its own means nothing without its service and model.
 */
export function changedSettings(
  shown: Settings,
  inForce: Settings,
  together: readonly (readonly string[])[] = []
): Settings {
  const changed = new Set(
    Object.keys(shown).filter(
      (key) => plain(shown[key]) !== plain(inForce[key])
    )
  );
  for (const group of together)
    if (group.some((key) => changed.has(key)))
      for (const key of group) if (key in shown) changed.add(key);
  return Object.fromEntries(
    Object.entries(shown).filter(([key]) => changed.has(key))
  );
}

/** What belongs together in a section, for {@link changedSettings}. */
export const SETTINGS_TOGETHER: Record<string, readonly (readonly string[])[]> =
  {
    tts: [['tts_service', 'service', 'model', 'xtts_model', 'voice']],
    stt: [['stt_engine', 'stt_model_quantization']],
    source_passages: [['min_chars', 'preferred_chars']]
  };
