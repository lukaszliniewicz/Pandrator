"""Make the links of the package descriptions work on PyPI.

The READMEs link to the other documents of the repository with relative paths,
which GitHub follows and PyPI does not. The publishing workflow runs this
before it builds the packages; nothing of it is committed.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path, PurePosixPath

REPOSITORY = "https://github.com/lukaszliniewicz/Pandrator"
READMES = ("README.md", "pandrator_manager/README.md", "pandrator_mcp/README.md")
_LINK = re.compile(r"(!?)(\[[^\]]*\]\()([^)\s]+)(\))")


def absolute_links(text: str, readme: str, ref: str) -> str:
    """Point the relative links of ``readme`` at the repository as of ``ref``."""

    folder = PurePosixPath(readme).parent

    def rewrite(match: re.Match[str]) -> str:
        image, opening, target, closing = match.groups()
        if target.startswith("#") or re.match(r"[a-z][a-z0-9+.-]*:", target, re.IGNORECASE):
            return match.group(0)
        path, hash_mark, anchor = target.partition("#")
        parts: list[str] = []
        for part in (folder / path).parts:
            if part == "..":
                parts.pop()
            elif part != ".":
                parts.append(part)
        kind = "raw" if image else "blob"
        return f"{image}{opening}{REPOSITORY}/{kind}/{ref}/{'/'.join(parts)}{hash_mark}{anchor}{closing}"

    return _LINK.sub(rewrite, text)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ref", help="the tag or commit that the links lead to")
    ref = parser.parse_args().ref
    root = Path(__file__).resolve().parents[1]
    for readme in READMES:
        path = root / readme
        path.write_text(
            absolute_links(path.read_text(encoding="utf-8"), readme, ref),
            encoding="utf-8",
            newline="\n",
        )


if __name__ == "__main__":
    main()
