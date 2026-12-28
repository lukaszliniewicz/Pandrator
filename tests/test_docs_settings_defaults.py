"""Documented setting defaults match the built-in defaults."""

from __future__ import annotations

import json
from pathlib import Path

from pandrator.web.settings_policy import BUILTIN_DEFAULTS

ROOT = Path(__file__).resolve().parents[1]


def _defaults() -> dict[str, object]:
    return {
        name: value
        for values in BUILTIN_DEFAULTS.values()
        for name, value in values.items()
    }


def _parse_default(cell: str) -> tuple[bool, object]:
    """Return whether the cell states a value, and the value.

    Words without backticks describe a default and are not compared.
    """
    cleaned = cell.strip()
    code = len(cleaned) > 1 and cleaned.startswith("`") and cleaned.endswith("`")
    if code:
        cleaned = cleaned[1:-1]
    if cleaned == "true":
        return True, True
    if cleaned == "false":
        return True, False
    if cleaned == "empty":
        return True, ""
    try:
        return True, json.loads(cleaned)
    except (ValueError, TypeError):
        pass
    try:
        return True, float(cleaned) if "." in cleaned else int(cleaned)
    except ValueError:
        return code, cleaned


def test_setting_default_tables_match_builtin_defaults() -> None:
    defaults = _defaults()
    checked = 0
    mismatches: list[str] = []
    for page in sorted((ROOT / "docs").rglob("*.md")):
        if page.name.startswith("release-"):
            continue
        lines = page.read_text(encoding="utf-8").splitlines()
        for index, line in enumerate(lines):
            if not (
                line.startswith("|")
                and "Setting" in line
                and "Default" in line
            ):
                continue
            for row in lines[index + 2 :]:
                if not row.startswith("|"):
                    break
                cells = [cell.strip() for cell in row.strip().strip("|").split("|")]
                if len(cells) < 2:
                    continue
                name = cells[0].strip("`")
                if not name or not name.replace("_", "").isalnum():
                    continue
                if name not in defaults:
                    continue
                literal, value = _parse_default(cells[1])
                if not literal:
                    continue
                expected = defaults[name]
                checked += 1
                if isinstance(expected, bool):
                    matches = value is expected
                elif isinstance(expected, float) and isinstance(value, (int, float)):
                    matches = abs(float(value) - expected) < 1e-9
                else:
                    matches = value == expected
                if not matches:
                    mismatches.append(
                        f"{page.relative_to(ROOT)}: {name} says {cells[1]}, built-in is {expected!r}"
                    )
    assert checked >= 80
    assert mismatches == []
