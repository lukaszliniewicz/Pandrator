"""The folders of the server stand in layers: each may import from those before it.

What does not keep to that yet is listed in ``upward_imports.txt``, beside the
test data. The list may only grow shorter: put a new module into the folder it
belongs to, or give what both sides need to a lower one.
"""

from __future__ import annotations

import ast
from pathlib import Path

PACKAGE = Path(__file__).parents[1] / "pandrator"
WEB = PACKAGE / "web"
KNOWN = Path(__file__).parent / "fixtures" / "upward_imports.txt"
LAYERS = (
    "db", "accounts", "projects", "ownership", "credentials", "access",
    "http", "settings", "jobs", "artifacts", "library", "providers",
    "voices", "sources", "subtitles", "media_edit", "transcription",
    "cast", "sounds", "plans", "generation", "repair",
    "exports", "dispatch", "workflow", "languages",
    "sessions", "project_copy", "public_links",
)  # fmt: skip


def _name(path: Path) -> str:
    parts = path.relative_to(PACKAGE.parent).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _imports(path: Path) -> set[str]:
    """The modules a file imports, wherever in the file it does so."""
    own = _name(path).split(".")
    package = own if path.name == "__init__.py" else own[:-1]
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.update(item.name for item in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else []
            module = ".".join([*base, *([node.module] if node.module else [])])
            found.add(module)
            found.update(f"{module}.{item.name}" for item in node.names)
    return found


def _layer(module: str) -> int:
    """The place of a module; what starts the server stands above all folders."""
    parts = module.split(".")
    return LAYERS.index(parts[2]) if len(parts) > 2 and parts[2] in LAYERS else len(LAYERS)


def test_every_folder_of_the_server_has_a_layer() -> None:
    folders = {path.parent.name for path in WEB.glob("*/__init__.py")}
    assert folders - {"migrations"} == set(LAYERS)


def test_imports_point_downwards_except_the_known_ones() -> None:
    files = {_name(path): path for path in WEB.rglob("*.py") if "migrations" not in path.parts}
    upwards = {
        f"{module} -> {target}"
        for module, path in files.items()
        for target in _imports(path) & files.keys()
        if target != "pandrator.web" and _layer(module) < _layer(target)
    }
    known = set(KNOWN.read_text(encoding="utf-8").splitlines())
    assert sorted(upwards - known) == [], "These imports point to a higher folder."
    assert sorted(known - upwards) == [], "These are gone: take them out of the list."


def test_the_logic_does_not_know_the_server() -> None:
    assert [
        str(path.relative_to(PACKAGE))
        for path in (PACKAGE / "logic").rglob("*.py")
        if any(name.startswith("pandrator.web") for name in _imports(path))
    ] == []
