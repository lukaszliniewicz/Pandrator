"""Turn a mix down for a moment where speech and sounds together would distort."""

from __future__ import annotations

import numpy as np

PCM_MIN, PCM_MAX = -32768, 32767
# 1 dB below full scale, because an MP3 or AAC file can peak higher than what it was made of.
CEILING = 32768 * 10 ** (-1 / 20)
STEP_SECONDS = 0.005
# The mix goes down and up again over this time on either side of a peak.
REACH_STEPS = 12


class PeakLimiter:
    """Takes float blocks of a mix in order and gives them back as PCM16 bytes.

    A mix that stays within 16 bits comes out as it went in. One that does not is lowered
    smoothly around the peak, and never cut. The end of what was pushed is held back until
    the next block shows whether a peak follows.
    """

    def __init__(self, rate: int) -> None:
        self._step = max(1, round(rate * STEP_SECONDS))
        self._held: np.ndarray | None = None
        # What the steps before the held samples would have needed.
        self._before = np.ones(2 * REACH_STEPS + 1)
        self.limited_samples = 0

    def push(self, samples: np.ndarray) -> bytes:
        held = samples if self._held is None else np.concatenate((self._held, samples))
        # Whole steps only, less those whose gain still depends on what follows.
        ready = len(held) // self._step - (2 * REACH_STEPS + 1)
        if ready <= 0:
            self._held = held
            return b""
        needed = self._needed(held)
        self._held = held[ready * self._step :].copy()
        output = self._lowered(held[: ready * self._step], needed)
        self._before = np.concatenate((self._before, needed[:ready]))[-len(self._before) :]
        return output

    def finish(self) -> bytes:
        held, self._held = self._held, None
        if held is None or not len(held):
            return b""
        after = np.ones(2 * REACH_STEPS + 1)
        return self._lowered(held, np.concatenate((self._needed(held), after)))

    def _needed(self, samples: np.ndarray) -> np.ndarray:
        """For each step the gain at which nothing in it would be cut."""
        over = (samples < PCM_MIN) | (samples > PCM_MAX)
        count = -(-len(samples) // self._step)
        needed = np.ones(count)
        if over.any():
            for step in np.unique(np.nonzero(over)[0] // self._step):
                part = samples[step * self._step : (step + 1) * self._step]
                needed[step] = CEILING / np.abs(part).max()
        return needed

    def _lowered(self, samples: np.ndarray, needed: np.ndarray) -> bytes:
        everything = np.concatenate((self._before, needed))
        if everything.min() < 1.0:
            self.limited_samples += int(np.count_nonzero((samples < PCM_MIN) | (samples > PCM_MAX)))
            samples = samples * self._gain(len(samples), everything)[:, np.newaxis]
        return np.rint(np.clip(samples, PCM_MIN, PCM_MAX)).astype("<i2").tobytes(order="C")

    def _gain(self, frames: int, needed: np.ndarray) -> np.ndarray:
        """A curve that is at most the needed gain at each frame and has no corners.

        The lowest gain within reach, then its average over a step less, so that the line
        between two steps stays below what both of them need.
        """
        first = len(self._before)
        count = -(-frames // self._step)
        lowest = np.array(
            [
                needed[max(0, index - REACH_STEPS) : index + REACH_STEPS + 1].min()
                for index in range(len(needed))
            ]
        )
        reach = REACH_STEPS - 1
        kernel = np.ones(2 * reach + 1) / (2 * reach + 1)
        smooth = np.convolve(np.pad(lowest, reach, mode="edge"), kernel, mode="valid")
        centres = (np.arange(-1, count + 1) + 0.5) * self._step
        values = smooth[first - 1 : first + count + 1]
        return np.interp(np.arange(frames) + 0.5, centres[: len(values)], values)


__all__ = ["PeakLimiter"]
