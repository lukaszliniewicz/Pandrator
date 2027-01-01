/**
 * A reading that never runs twice at once, for changes that arrive while the page
 * is in use. Asked for while one is under way it runs once more afterwards, since
 * the answer on its way may be older than the change. The reading shows its own
 * errors; the promise ends when nothing is left to read.
 */
export function oneReading(read: () => Promise<unknown>): () => Promise<void> {
  let running: Promise<void> | undefined;
  let again = false;
  const run = async () => {
    do {
      again = false;
      try {
        await read();
      } catch {
        /* The next change asks again. */
      }
    } while (again);
    running = undefined;
  };
  return () => {
    again = true;
    return (running ??= run());
  };
}
