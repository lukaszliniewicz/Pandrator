/** SQLite dates without an offset are UTC, just like the API's aware dates. */
export function apiTimestamp(value: string | null | undefined): number {
  if (!value) return NaN;
  return Date.parse(
    /(?:Z|[+-]\d{2}:?\d{2})$/i.test(value) ? value : `${value}Z`
  );
}

export function formatRunDuration(seconds: number): string {
  const rounded = Math.max(0, Math.round(seconds));
  if (rounded < 60) return `${rounded}s`;
  const minutes = Math.floor(rounded / 60);
  if (minutes < 60)
    return `${minutes}m${rounded % 60 ? ` ${rounded % 60}s` : ''}`;
  return `${Math.floor(minutes / 60)}h${minutes % 60 ? ` ${minutes % 60}m` : ''}`;
}

/**
 * A deliberately approximate projection from this run's elapsed time/progress.
 *
 * `standing` is how long the progress has not moved. The projection is the one
 * from its last step, less that time: an estimate counts down. Dividing by the
 * whole elapsed time made it grow for as long as a step lasted (5, 10, then 15
 * minutes while a model was being downloaded).
 */
export function estimatedRemaining(
  elapsed: number | null,
  progress: number | null | undefined,
  standing = 0
): string {
  if (progress != null && progress >= 1) return 'Finishing…';
  if (
    elapsed == null ||
    !Number.isFinite(elapsed) ||
    elapsed - standing < 10 ||
    progress == null ||
    !Number.isFinite(progress) ||
    progress < 0.01
  )
    return 'Estimating…';
  const seconds = ((elapsed - standing) * (1 - progress)) / progress - standing;
  // It takes longer than the steps before it: nobody knows how much longer.
  if (standing > 0 && seconds <= 0) return 'Estimating…';
  if (seconds < 60) return 'Under a minute';
  // Minute precision avoids suggesting a second-by-second promise.
  return `About ${formatRunDuration(Math.round(seconds / 60) * 60)}`;
}

export function formatRunCost(cost: number | null): string {
  if (cost == null) return 'not metered';
  if (cost === 0) return '$0.00';
  return cost < 0.01 ? `$${cost.toFixed(6)}` : `$${cost.toFixed(4)}`;
}
