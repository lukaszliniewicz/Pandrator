/** The entries of a setting made of names and values, such as a glossary.
 *
 * A glossary may also be kept as a list of `{ source, target }`, which an assistant or a
 * script saved; the program reads `term`, `translation` and `value` too, and passes over
 * an entry that lacks one half. */
export function namedValues(value: unknown): Record<string, unknown> {
  if (!Array.isArray(value))
    return value && typeof value === 'object'
      ? { ...(value as Record<string, unknown>) }
      : {};
  return Object.fromEntries(
    value
      .map((item) => [
        String(item?.source || item?.term || '').trim(),
        String(item?.target || item?.translation || item?.value || '').trim()
      ])
      .filter(([name, text]) => name && text)
  );
}

/** With an entry more: a word where the others are words, and otherwise a number. */
export function withNamedValue(
  value: unknown,
  name: string
): Record<string, unknown> {
  const entries = namedValues(value);
  const words =
    Array.isArray(value) ||
    Object.values(entries).some((item) => typeof item === 'string');
  return { ...entries, [name]: words ? '' : 0 };
}
