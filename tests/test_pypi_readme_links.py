"""The package descriptions on PyPI lead to documents that are there."""

import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "pypi_readme_links", ROOT / "scripts" / "pypi_readme_links.py"
)
assert _SPEC is not None and _SPEC.loader is not None
links = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(links)


def test_only_relative_links_change() -> None:
    text = (
        "[a](docs/a.md) [b](../docs/b.md#part) [c](https://example.org/c) "
        "[d](#here) [e](mailto:a@example.org) ![f](docs/f.png)"
    )
    base = f"{links.REPOSITORY}/blob/v1"
    assert links.absolute_links(text, "part/README.md", "v1") == (
        f"[a]({base}/part/docs/a.md) [b]({base}/docs/b.md#part) [c](https://example.org/c) "
        f"[d](#here) [e](mailto:a@example.org) ![f]({links.REPOSITORY}/raw/v1/part/docs/f.png)"
    )


def test_every_rewritten_link_names_a_file() -> None:
    found = 0
    for readme in links.READMES:
        text = links.absolute_links((ROOT / readme).read_text(encoding="utf-8"), readme, "v1")
        for path in re.findall(rf"{links.REPOSITORY}/(?:blob|raw)/v1/([^)#\s]+)", text):
            assert (ROOT / path).exists(), (readme, path)
            found += 1
    assert found > 20
