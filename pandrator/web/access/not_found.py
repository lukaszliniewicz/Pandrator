"""Shared base for expected missing-resource errors."""

from __future__ import annotations


class NotFound(KeyError):
    """A named resource is absent or invisible to the current actor."""
