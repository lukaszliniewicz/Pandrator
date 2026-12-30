"""Conservative trailing inhale detection for a bounded PCM16 take suffix."""

import numpy as np


def _channel_tail(samples: np.ndarray, rate: int) -> tuple[int, int] | None:
    # Inspect 20 ms windows. Require a substantial pause after audible speech,
    # and consider only the last isolated group, even if an earlier one fits.
    # Any silence may follow it: a take padded with trailing silence still
    # ends in that breath. A quiet sound less than 180 ms after the breath
    # joins its group, as a second intake does, so a whispered word right
    # after a breath is muted with it.
    width = round(rate / 50)
    frames = np.pad(samples, (0, -samples.size % width)).reshape(-1, width)
    rms = np.sqrt(np.mean(frames**2, axis=1))
    peak = rms.max()
    active = np.flatnonzero(rms > max(4, peak * 0.005))
    gaps = np.flatnonzero(np.diff(active) >= 9)
    if not gaps.size:
        return None
    first = int(active[gaps[-1] + 1])
    stop = int(active[-1]) + 1
    if not 10 <= stop - first <= 35:
        return None
    levels = rms[first:stop]
    # A gentle onset and sustained quiet body. Allow a brief loud intake at
    # the end, but never a loud sustained event or a cluster of short clicks.
    if (
        levels.max() > peak * 0.28
        or np.median(levels) > peak * 0.10
        or levels[0] * 2 > levels[1:6].max()
        or np.count_nonzero(levels > peak * 0.005) < levels.size * 0.85
    ):
        return None

    # Linear autocorrelation over speech pitch periods (80-450 Hz). Look
    # for clear voicing before the pause and veto periodicity in the tail.
    power = np.abs(np.fft.rfft(frames, n=2 * width)) ** 2
    corr = np.fft.irfft(power)
    periodicity = corr[:, round(rate / 450) : round(rate / 80)].max(axis=1)
    periodicity /= np.maximum(1, corr[:, 0])
    voiced = (periodicity > 0.32) & (rms > peak * 0.10)
    if np.count_nonzero(voiced[:first]) < 5 or periodicity[first:stop].max() > 0.38:
        return None

    # Most windows should have diffuse energy across the middle and upper
    # speech bands. Reject bass-heavy, narrow and sibilant endings.
    spectrum = power[first:stop]
    hz = np.fft.rfftfreq(2 * width, 1 / rate)
    total = np.maximum(1, spectrum.sum(axis=1))
    middle = spectrum[:, (hz >= 500) & (hz < 3500)].sum(axis=1) / total
    high = spectrum[:, hz >= 3500].sum(axis=1) / total
    diffuse = (middle > 0.4) & (high > 0.05) & (high < 0.55)
    if np.count_nonzero(diffuse) < levels.size * 0.60:
        return None
    return (first - 2) * width, min(samples.size, (stop + 2) * width)


def detect_tail(pcm: bytes, rate: int, channels: int) -> tuple[int, int] | None:
    """Return half-open frame bounds including ramps, relative to this suffix."""
    if rate < 12000 or channels not in (1, 2) or not pcm or len(pcm) % (2 * channels):
        return None
    if len(pcm) > 3 * rate * channels * 2:
        return None
    frames = np.frombuffer(pcm, dtype="<i2").reshape(-1, channels).astype(float)
    # Never suppress another channel on the strength of just one.
    bounds = _channel_tail(frames[:, 0], rate)
    if bounds and channels == 2 and _channel_tail(frames[:, 1], rate) != bounds:
        return None
    return bounds


def apply_tail(
    pcm: bytes,
    rate: int,
    channels: int,
    bounds: tuple[int, int],
    offset: int = 0,
    *,
    ends_at_eof: bool = False,
) -> bytes:
    """Mute a detected event with 10 ms cosine ramps in suffix frame coordinates."""
    start, end = bounds
    left = max(offset, start)
    right = min(offset + len(pcm) // (2 * channels), end)
    if right <= left:
        return pcm
    positions = np.arange(left, right)
    # A cut-off inhale can have a loud final sample. Only fade back up
    # when there is more of the take to play.
    distance = positions - start
    if not ends_at_eof:
        distance = np.minimum(distance, end - 1 - positions)
    gain = 0.5 + 0.5 * np.cos(np.pi * np.minimum(1, distance / max(1, round(rate / 100))))
    result = np.frombuffer(pcm, dtype="<i2").reshape(-1, channels).copy()
    region = result[left - offset : right - offset]
    region[:] = np.rint(region * gain[:, None])
    return result.tobytes()
