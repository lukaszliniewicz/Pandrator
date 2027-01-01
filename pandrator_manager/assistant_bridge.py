"""The command with which an assistant on this computer reaches Pandrator.

It is ``mcp-stdio``, which finds the installation when it runs: the entry holds no
key and stays good after updates.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from .components.slots import active_component_path
from .context import WorkspaceLayout
from .launcher_runtime import stable_launcher_path


def environment_problem(layout: WorkspaceLayout) -> str | None:
    """Why the application cannot run a command yet, if that is the reason."""

    active = active_component_path(layout, "pandrator")
    roots = [root for root in (active, layout.root / "Pandrator", layout.root) if root]
    roots.append(layout.environments / "pandrator_installer")
    name = ("python.exe",) if os.name == "nt" else ("bin", "python")
    if any(root.joinpath(".pixi", "envs", "default", *name).is_file() for root in roots):
        return None
    # The application makes its Python environment at its first start.
    if active is not None or (layout.root / "Pandrator" / "pixi.toml").is_file():
        return "Start Pandrator once, then run this again."
    return "Pandrator is not installed here yet. Install it and start it once, then run this again."


def stdio_entry(layout: WorkspaceLayout) -> tuple[str, list[str]]:
    """The durable command that starts the managed MCP server over stdio."""

    launcher = stable_launcher_path(layout)
    if bool(getattr(sys, "frozen", False)) and launcher.is_file():
        return (
            str(launcher),
            ["--workspace", str(layout.workspace), "mcp-stdio"],
        )
    return (
        sys.executable,
        [
            "-m",
            "pandrator_manager",
            "--workspace",
            str(layout.workspace),
            "mcp-stdio",
        ],
    )


def launcher_missing(layout: WorkspaceLayout) -> bool:
    """Whether what ``stdio_entry`` names cannot be started.

    A packaged Manager is no Python: without its launcher nothing takes the arguments.
    """

    started = stable_launcher_path(layout) if getattr(sys, "frozen", False) else sys.executable
    return not Path(started).is_file()


def stdio_unavailable(layout: WorkspaceLayout, python: Path) -> str | None:
    """Why the bridge would not start now; ``python`` is the application's."""

    if not python.is_file():
        return (
            "Pandrator is not installed or has not been started yet; install it "
            "and start it once, then try again."
        )
    problem = environment_problem(layout)
    if problem is not None:
        if problem == "Start Pandrator once, then run this again.":
            return "Start Pandrator once, then try again."
        return (
            "Pandrator is not installed or has not been started yet; install it "
            "and start it once, then try again."
        )
    if not layout.mcp_configuration.is_file():
        return "Start Pandrator once, then try again."
    return None
