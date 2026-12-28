type Area = 'localStorage' | 'sessionStorage';

/**
 * What this browser remembers for the page. A browser that blocks cookies
 * refuses even to look: the page then goes on without it.
 */
export function remembered(key: string, area: Area = 'localStorage') {
  try {
    return globalThis[area]?.getItem(key) ?? null;
  } catch {
    return null;
  }
}

export function remember(
  key: string,
  value: string | null,
  area: Area = 'localStorage'
) {
  try {
    if (value === null) globalThis[area]?.removeItem(key);
    else globalThis[area]?.setItem(key, value);
  } catch {
    /* Only a convenience is lost. */
  }
}
