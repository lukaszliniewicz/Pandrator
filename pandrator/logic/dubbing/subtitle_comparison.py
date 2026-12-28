"""Small SRT reading helper shared by the bilingual ASS writer."""

from __future__ import annotations

import os
from typing import Any

from .srt_utils import parse_srt


def _segments(path: str) -> list[Any]:
    if not path or not os.path.isfile(path):
        return []
    with open(path, "r", encoding="utf-8-sig") as handle:
        return parse_srt(handle.read())
