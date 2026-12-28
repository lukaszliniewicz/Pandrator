"""Validate public Markdown documentation without network access."""

from __future__ import annotations

import argparse
import re
import subprocess
from collections import Counter
from pathlib import Path
from urllib.parse import unquote, urlsplit

_LINK_RE = re.compile(
    r"!?\[[^\]]*\]\((?P<target><[^>]+>|[^\s)]+)(?:\s+[^)]*)?\)",
    re.MULTILINE,
)
_HEADING_RE = re.compile(r"^(#{1,6})\s+(?P<title>.+?)\s*#*\s*$", re.MULTILINE)
_INLINE_LINK_RE = re.compile(r"!?\[([^\]]+)\]\([^)]+\)")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_FORBIDDEN_PUBLIC_DOCUMENTS = frozenset(
    {
        "agents.md",
        "passive_dispatcher_field_notes.md",
        "subtitle_pipeline_review.md",
        "release-acceptance.md",
    }
)
_REQUIRED_INDEX = Path("docs/README.md")
# PyPI shows these pages as the packages' descriptions and resolves no relative link.
_PACKAGE_PAGES = frozenset(
    {
        Path("README.md"),
        Path("pandrator_manager/README.md"),
        Path("pandrator_mcp/README.md"),
    }
)
_OWN_PAGE_RE = re.compile(
    r"^https://github\.com/lukaszliniewicz/Pandrator/(?:blob|tree)/main/(?P<path>.+)$"
)
_PRIVATE_ROOTS = frozenset({".local-notes", "review-notes", "reviews"})
_PRIVATE_DOC_SECTIONS = frozenset({"development", "plans", "research", "reports"})


def _public_paths(root: Path) -> tuple[Path, ...]:
    result = subprocess.run(
        [
            "git",
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            "-z",
        ],
        cwd=root,
        check=True,
        capture_output=True,
    )
    paths = [
        Path(raw.decode("utf-8"))
        for raw in result.stdout.split(b"\0")
        if raw and (root / Path(raw.decode("utf-8"))).is_file()
    ]
    return tuple(sorted(paths))


def _tracked_markdown(root: Path) -> tuple[Path, ...]:
    return tuple(
        path for path in _public_paths(root) if path.suffix.casefold() in {".md", ".markdown"}
    )


def _private_path(relative: Path) -> bool:
    parts = tuple(part.casefold() for part in relative.parts)
    return (
        (any(part in _PRIVATE_ROOTS for part in parts))
        or (
            any(
                parts[index] == "docs" and parts[index + 1] in _PRIVATE_DOC_SECTIONS
                for index in range(len(parts) - 1)
            )
        )
        or relative.name.casefold() in _FORBIDDEN_PUBLIC_DOCUMENTS
    )


def _heading_slug(title: str) -> str:
    visible = _INLINE_LINK_RE.sub(r"\1", title)
    visible = _HTML_TAG_RE.sub("", visible)
    visible = visible.replace("`", "").replace("*", "").replace("_", "")
    normalized = "".join(
        character
        for character in visible.casefold()
        if character.isalnum() or character in {" ", "-"}
    )
    return re.sub(r"\s", "-", normalized.strip())


def _anchors(path: Path) -> frozenset[str]:
    counts: Counter[str] = Counter()
    anchors: set[str] = set()
    text = path.read_text(encoding="utf-8")
    for match in _HEADING_RE.finditer(text):
        base = _heading_slug(match.group("title"))
        if not base:
            continue
        suffix = counts[base]
        counts[base] += 1
        anchors.add(base if suffix == 0 else f"{base}-{suffix}")
    return frozenset(anchors)


def _local_target(
    *,
    source: Path,
    target: str,
    root: Path,
) -> tuple[Path, str] | None:
    cleaned = target[1:-1] if target.startswith("<") and target.endswith(">") else target
    if own_page := _OWN_PAGE_RE.match(cleaned):
        # The same file in this checkout: an address of our own is checked like a path.
        source, cleaned = root / "README.md", own_page.group("path")
    elif source.relative_to(root) in _PACKAGE_PAGES and not (
        cleaned.startswith("#") or urlsplit(cleaned).scheme
    ):
        raise ValueError(
            "this page is also shown on PyPI: link to "
            "https://github.com/lukaszliniewicz/Pandrator/blob/main/..."
        )
    parsed = urlsplit(cleaned)
    if parsed.scheme.casefold() == "file":
        raise ValueError("local workstation file links are not public documentation")
    if parsed.scheme or parsed.netloc:
        return None
    if cleaned.startswith("//"):
        return None
    raw_path, separator, raw_fragment = cleaned.partition("#")
    if raw_path.startswith("/"):
        raise ValueError("repository-local links must be relative")
    selected = source if not raw_path else source.parent / unquote(raw_path)
    resolved = selected.resolve(strict=False)
    repository = root.resolve(strict=True)
    if not resolved.is_relative_to(repository):
        raise ValueError("link escapes the repository")
    return resolved, unquote(raw_fragment) if separator else ""


def check_repository(root: Path) -> list[str]:
    repository = root.resolve(strict=True)
    documents = _tracked_markdown(repository)
    errors: list[str] = []
    resolved_documents = {repository / path for path in documents}

    if repository / _REQUIRED_INDEX not in resolved_documents:
        errors.append(f"missing required documentation index: {_REQUIRED_INDEX}")

    for relative in _public_paths(repository):
        if _private_path(relative):
            errors.append(f"internal material must remain untracked: {relative.as_posix()}")

    for relative in documents:
        if (
            relative.name.casefold() in _FORBIDDEN_PUBLIC_DOCUMENTS
            or relative.name.upper().startswith("RELEASE_NOTES")
        ):
            errors.append(f"internal or release-only document is tracked: {relative}")

    indexed_pages: set[Path] = set()
    for relative in documents:
        source = repository / relative
        text = source.read_text(encoding="utf-8")
        for match in _LINK_RE.finditer(text):
            raw_target = match.group("target")
            try:
                target = _local_target(source=source, target=raw_target, root=repository)
            except ValueError as error:
                errors.append(f"{relative}: {raw_target}: {error}")
                continue
            if target is None:
                continue
            target_path, fragment = target
            if _private_path(target_path.relative_to(repository)):
                errors.append(
                    f"{relative}: internal material is not a public link target {raw_target}"
                )
                continue
            if not target_path.exists():
                errors.append(f"{relative}: missing local link target {raw_target}")
                continue
            if (
                target_path.suffix.casefold() in {".md", ".markdown"}
                and target_path not in resolved_documents
            ):
                errors.append(f"{relative}: Markdown link target is not public {raw_target}")
                continue
            if relative == _REQUIRED_INDEX and target_path.suffix.casefold() in {
                ".md",
                ".markdown",
            }:
                indexed_pages.add(target_path)
            if fragment:
                heading_path = target_path
                if heading_path.is_dir():
                    heading_path = heading_path / "README.md"
                if heading_path.suffix.casefold() not in {".md", ".markdown"}:
                    errors.append(
                        f"{relative}: fragment points to a non-Markdown target {raw_target}"
                    )
                elif fragment.casefold() not in _anchors(heading_path):
                    errors.append(f"{relative}: missing heading fragment {raw_target}")

    for page in sorted(
        path for path in resolved_documents if path.is_relative_to(repository / "docs")
    ):
        if page == repository / _REQUIRED_INDEX:
            continue
        if page not in indexed_pages:
            errors.append(
                f"{page.relative_to(repository)}: public page is not linked from docs/README.md"
            )
    return errors


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Validate public Markdown paths, anchors, and navigation."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root (defaults to the checkout containing this script).",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    errors = check_repository(args.root)
    if errors:
        for error in errors:
            print(f"documentation error: {error}")
        return 1
    document_count = len(_tracked_markdown(args.root.resolve(strict=True)))
    print(f"Documentation check passed for {document_count} public Markdown files.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
