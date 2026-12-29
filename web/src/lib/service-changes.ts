type Fields = object & { settings?: Record<string, unknown> };

const same = (one: unknown, other: unknown) =>
  JSON.stringify(one ?? null) === JSON.stringify(other ?? null);

function changedIn<T extends object>(before: T, after: T): Partial<T> {
  const keys = Object.keys({ ...before, ...after }) as (keyof T)[];
  return Object.fromEntries(
    keys
      .filter((key) => !same(before[key], after[key]))
      .map((key) => [key, after[key]])
  ) as Partial<T>;
}

/** What somebody changed in a dialog, of the settings only the keys. */
export function changedFields<T extends Fields>(before: T, after: T) {
  const changed = changedIn<Fields>(before, after);
  if (changed.settings)
    changed.settings = changedIn(before.settings ?? {}, after.settings ?? {});
  return changed as Partial<T>;
}

/**
 * The changes put into the service as it is saved now, so that what somebody
 * else has saved meanwhile stays.
 */
export function withChanges<T extends Fields>(
  saved: T,
  changes: Partial<T>
): T {
  const settings = changes.settings && {
    settings: { ...saved.settings, ...changes.settings }
  };
  return { ...saved, ...changes, ...settings };
}
