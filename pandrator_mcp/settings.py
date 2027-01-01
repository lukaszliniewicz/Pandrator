"""Sidecar settings that never contain downstream secret values."""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from .toolsets import parse_toolsets

DEFAULT_MAXIMUM_WAIT_SECONDS = 45


def default_maximum_wait_seconds() -> int:
    """Read the server-side wait ceiling from the process environment."""

    configured = str(os.environ.get("PANDRATOR_MCP_MAX_WAIT_SECONDS") or "").strip()
    if not configured:
        return DEFAULT_MAXIMUM_WAIT_SECONDS
    try:
        value = int(configured)
    except ValueError as error:
        raise ValueError(
            "PANDRATOR_MCP_MAX_WAIT_SECONDS must be a whole number of seconds."
        ) from error
    if not 1 <= value <= 3_600:
        raise ValueError("PANDRATOR_MCP_MAX_WAIT_SECONDS must be between 1 and 3600.")
    return value


def default_configuration_path() -> Path:
    configured = str(os.environ.get("PANDRATOR_MCP_CONFIG") or "").strip()
    if configured:
        return Path(configured).expanduser()
    if os.name == "nt":
        root = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
        return root / "Pandrator" / "mcp-targets.json"
    root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return root / "pandrator" / "mcp-targets.json"


class McpSettings(BaseModel):
    """Process configuration selected outside model-visible tool arguments."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    target_name: str = Field(min_length=1, max_length=80)
    configuration_path: Path = Field(default_factory=default_configuration_path)
    request_timeout_seconds: float = Field(default=15.0, ge=1.0, le=120.0)
    maximum_wait_seconds: int = Field(
        default_factory=default_maximum_wait_seconds,
        ge=1,
        le=3_600,
    )
    #: The sets of tools to offer; none means all of them (``toolsets.py``).
    toolsets: tuple[str, ...] = Field(
        default_factory=lambda: parse_toolsets(os.environ.get("PANDRATOR_MCP_TOOLSETS"))
    )
    read_only: bool = Field(
        default_factory=lambda: (
            str(os.environ.get("PANDRATOR_MCP_READ_ONLY") or "").strip().lower()
            in {"1", "true", "yes", "on"}
        )
    )
    maximum_response_bytes: int = Field(
        default=8 * 1024 * 1024,
        ge=64 * 1024,
        le=16 * 1024 * 1024,
    )
