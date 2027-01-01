"""What the name of a source file says about the book."""

from __future__ import annotations

import os
import re
from typing import Any

# Uploads are kept as <id>-<name>.
_UPLOAD_ID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-"
    r"[0-9a-f]{12}-",
    re.IGNORECASE,
)


def name_without_upload_id(filename: str) -> str:
    """The name that a file had when it was uploaded."""
    return _UPLOAD_ID_RE.sub("", str(filename or ""))


def metadata_from_filename(filename: str) -> dict[str, list[dict[str, Any]]]:
    """Guess title and author from names like "Author - Title.epub"."""
    stem = os.path.splitext(name_without_upload_id(filename))[0]
    cleaned = re.sub(r"[_]+", " ", stem).strip()
    if not cleaned:
        return {}

    candidates: dict[str, list[dict[str, Any]]] = {
        "title": [{"value": cleaned, "source": "filename", "confidence": 0.4}]
    }
    for separator in (" - ", " -- ", " by "):
        if separator not in cleaned:
            continue
        left, right = [part.strip() for part in cleaned.split(separator, 1)]
        if not left or not right:
            continue
        if separator.strip().lower() == "by":
            candidates = {
                "title": [{"value": left, "source": "filename", "confidence": 0.55}],
                "author": [{"value": right, "source": "filename", "confidence": 0.45}],
            }
        else:
            candidates = {
                "title": [{"value": right, "source": "filename", "confidence": 0.45}],
                "author": [{"value": left, "source": "filename", "confidence": 0.35}],
            }
        break
    return candidates
