"""Why a file cannot be a source, for the routes that take it in."""

from __future__ import annotations


class SubtitleValidationError(ValueError):
    """The uploaded file is complete but does not contain valid timed cues."""
