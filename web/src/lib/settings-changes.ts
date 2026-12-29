type Settings = Record<string, unknown>;

/** Written by a person, so that "default" is a word like any other. */
const FREE_TEXT = new Set(['instructions']);

/** Absent, empty and "default" all mean: nothing was chosen here. */
const plain = (key: string, value: unknown) => {
  if (value === undefined || value === null) return '""';
  if (value === 'default' && !FREE_TEXT.has(key)) return '""';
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
      (key) => plain(key, shown[key]) !== plain(key, inForce[key])
    )
  );
  for (const group of together)
    if (group.some((key) => changed.has(key)))
      for (const key of group) if (key in shown) changed.add(key);
  return Object.fromEntries(
    Object.entries(shown).filter(([key]) => changed.has(key))
  );
}

const same = (one: unknown, other: unknown) =>
  JSON.stringify(one) === JSON.stringify(other);

/**
 * What a person changed from `before` to `draft`, made on `now` as well: the
 * same settings after somebody else saved them. A field that was emptied stays
 * empty, and one that was given back to the defaults is not in the result.
 */
export function withEdits(
  now: Settings,
  before: Settings,
  draft: Settings
): Settings {
  const result = { ...now };
  for (const key of new Set([...Object.keys(before), ...Object.keys(draft)])) {
    if (key in before === key in draft && same(before[key], draft[key]))
      continue;
    if (key in draft) result[key] = draft[key];
    else delete result[key];
  }
  return result;
}

/** The same for settings in groups, as in a workflow: each group on its own. */
export function withEditsInside(
  now: Settings,
  before: Settings,
  draft: Settings
): Settings {
  const group = (value: unknown): value is Settings =>
    typeof value === 'object' && value !== null && !Array.isArray(value);
  const result = withEdits(now, before, draft);
  for (const [key, value] of Object.entries(draft))
    if (group(value) && group(now[key]) && group(before[key]))
      result[key] = withEdits(now[key], before[key], value);
  return result;
}

/** What belongs together in a section, for {@link changedSettings}. */
export const SETTINGS_TOGETHER: Record<string, readonly (readonly string[])[]> =
  {
    tts: [['tts_service', 'service', 'model', 'xtts_model', 'voice']],
    stt: [['stt_engine', 'stt_model_quantization']],
    source_passages: [['min_chars', 'preferred_chars']]
  };
