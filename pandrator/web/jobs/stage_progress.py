"""Progress of a part, told as progress of the whole job."""

from __future__ import annotations

import re


def scaled_progress_callback(progress, start: float, end: float):
    """Map a child operation's 0..1 progress into a reserved job span."""
    lower = max(0.0, min(1.0, float(start)))
    upper = max(lower, min(1.0, float(end)))

    def report(value: float, detail: str | None = None) -> None:
        try:
            fraction = max(0.0, min(1.0, float(value)))
        except (TypeError, ValueError):
            fraction = 0.0
        progress(lower + (upper - lower) * fraction, detail)

    return report


def fraction_message_callback(progress, start: float, end: float):
    """Map messages containing ``current/total`` into a bounded progress span."""
    mapped = scaled_progress_callback(progress, start, end)
    last_fraction = 0.0

    def report(message: str) -> None:
        nonlocal last_fraction
        detail = str(message)
        matches = re.findall(r"(\d+)\s*/\s*(\d+)", detail)
        if matches:
            current, total = (int(value) for value in matches[0])
            if total > 0:
                # These messages are emitted immediately before the numbered
                # unit starts, so only earlier units are complete.
                last_fraction = max(
                    last_fraction,
                    max(0.0, min(1.0, (current - 1) / total)),
                )
        mapped(last_fraction, detail)

    return report
