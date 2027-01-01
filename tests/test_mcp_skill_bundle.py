"""Checks that the bundled Pandrator workflow skill matches its MCP contracts."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import get_args

import pytest

from pandrator_mcp.schemas.generation import GenerateSpeechPlanInput, RegenerateSegmentsInput

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "pandrator_mcp" / "skills" / "pandrator-workflows"
GUIDES = ROOT / "pandrator_mcp" / "guides"


def test_skill_entrypoint_metadata_and_reference_links() -> None:
    body = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    assert body.startswith("---\nname: pandrator-workflows\n")
    assert "\ndescription: " in body.split("---", 2)[1]
    links = set(re.findall(r"\]\((references/[^)#]+)(?:#[^)]*)?\)", body))
    assert links
    for rel in links:
        assert (SKILL / rel).is_file(), rel


def test_skill_icons_and_wheel_package_data() -> None:
    metadata = (SKILL / "agents" / "openai.yaml").read_text(encoding="utf-8")
    for key in ("icon_small", "icon_large"):
        match = next(
            (
                line.split(":", 1)[1].strip().strip(chr(34))
                for line in metadata.splitlines()
                if line.strip().startswith(f"{key}:")
            ),
            None,
        )
        assert match, f"Missing {key} metadata"
        assert (SKILL / match).is_file(), key
    assert 'xmlns="http://www.w3.org/2000/svg"' in (SKILL / "assets" / "icon.svg").read_text()
    config = tomllib.loads((ROOT / "pandrator_mcp" / "pyproject.toml").read_text())
    assert "skills/**" in config["tool"]["setuptools"]["package-data"]["pandrator_mcp"]


def test_every_page_of_the_skill_is_linked_from_its_entrypoint() -> None:
    body = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    pages = {path.relative_to(SKILL).as_posix() for path in (SKILL / "references").glob("*.md")}
    assert pages == set(re.findall(r"\]\((references/[^)#]+)(?:#[^)]*)?\)", body))


def _documentation_pages() -> list[Path]:
    return [
        *sorted(SKILL.rglob("*.md")),
        *sorted(GUIDES.glob("*.md")),
        ROOT / "pandrator_mcp" / "README.md",
        GUIDES / "index.json",
    ]


@pytest.mark.parametrize("model", [RegenerateSegmentsInput, GenerateSpeechPlanInput])
def test_historical_generation_selector_matches_documentation(model: type) -> None:
    assert {"settings_source", "settings_source_run_id"} <= set(model.model_fields)
    choices = set(get_args(model.model_fields["settings_source"].annotation))
    assert choices == {"current", "run", "matching_run"}
    docs = (GUIDES / "generation-controls.md").read_text(encoding="utf-8")
    assert "`settings_source_run_id`" in docs
    assert '`settings_source="matching_run"`' in docs
    for page in _documentation_pages():
        text = page.read_text(encoding="utf-8")
        assert "settings_generation_run_id" not in text, page
        for value in re.findall(r'settings_source\s*=\s*"([A-Za-z_]+)"', text):
            assert value in choices, (page, value)


def test_what_a_repair_a_cut_or_a_missing_language_does_is_documented() -> None:
    dubbing = (GUIDES / "dubbing-voiceover.md").read_text(encoding="utf-8")
    assert "`no_effect`" in dubbing and "`skipped`" in dubbing
    assert "pandrator_repair_generation_timing" in dubbing
    subtitles = (GUIDES / "subtitles.md").read_text(encoding="utf-8")
    assert '`subtitle_selection="dual"`' in subtitles
    assert '`subtitle_mode="soft"`' in subtitles
    workflows = (GUIDES / "workflows.md").read_text(encoding="utf-8")
    assert "media_edit_word_timing_incomplete" in workflows
