"""Shared rule for documents whose speakers were never labelled."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any


def document_has_speaker_labels(
    cues: Iterable[Mapping[str, Any]],
    words: Iterable[Mapping[str, Any]] | None = None,
) -> bool:
    """Return True when any cue or timed word carries a speaker label.

    An imported SRT or a transcript made without diarisation leaves every
    speaker empty. That is different from a document where only some rows are
    labelled: in the first case the empty values say nothing about identity,
    while in the second case a missing label is a barrier that must be kept.
    """

    return bool(
        any(str(item.get("speaker") or "").strip() for item in cues)
        or any(str(item.get("speaker") or "").strip() for item in (words or ()))
    )


def same_speaker(left: str, right: str, *, labels_expected: bool) -> bool:
    """Compare speaker values, treating an unlabelled document as one speaker."""

    if not labels_expected:
        return True
    left_value = str(left or "").strip()
    right_value = str(right or "").strip()
    return bool(left_value) and left_value == right_value
