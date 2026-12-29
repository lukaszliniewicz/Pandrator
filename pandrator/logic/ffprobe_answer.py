"""Read what ffprobe answers as JSON."""

from __future__ import annotations

import json
from typing import Any


def read_ffprobe_json(answer: str | bytes) -> Any:
    """Parse an answer of ffprobe, also one without its last brace.

    ffprobe 8.1 on a busy Windows computer now and then ends before it has
    written the last line of its answer, and reports success all the same (21
    of 3000 runs, eight at a time). Everything before that line is there.
    """

    text = answer.decode("utf-8", "replace") if isinstance(answer, bytes) else answer
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        try:
            return json.loads(text + "}")
        except json.JSONDecodeError:
            pass
        raise
