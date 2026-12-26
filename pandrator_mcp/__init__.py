"""Pandrator's application-independent MCP sidecar."""

from __future__ import annotations

from .catalog import ACTION_CATALOG, ActionCatalog, ActionSpec
from .targets import TargetProfile, TargetRegistry

__version__ = "0.9.10"
MCP_CONTRACT_REVISION = "2026-11-18.1"

__all__ = [
    "ACTION_CATALOG",
    "MCP_CONTRACT_REVISION",
    "ActionCatalog",
    "ActionSpec",
    "TargetProfile",
    "TargetRegistry",
    "__version__",
]
