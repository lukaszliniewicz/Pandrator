"""The pages offer the same types of recordings as the server takes."""

import re
from pathlib import Path

import pytest

from pandrator.logic.source_media import (
    AUDIO_SOURCE_EXTENSIONS,
    VIDEO_SOURCE_EXTENSIONS,
)

PAGE_TYPES = Path(__file__).parents[1] / "web" / "src" / "lib" / "source-types.ts"


@pytest.mark.parametrize(
    ("name", "taken"),
    [("VIDEO", VIDEO_SOURCE_EXTENSIONS), ("AUDIO", AUDIO_SOURCE_EXTENSIONS)],
)
def test_the_pages_list_what_the_server_takes(name: str, taken: frozenset[str]) -> None:
    listed = re.search(
        rf"^const {name} =\s*'([a-z0-9 ]+)'", PAGE_TYPES.read_text(encoding="utf-8"), re.MULTILINE
    )
    assert listed is not None
    assert sorted(f".{kind}" for kind in listed.group(1).split()) == sorted(taken)
