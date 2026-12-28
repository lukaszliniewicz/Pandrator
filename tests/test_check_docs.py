"""Private maintainer records cannot masquerade as public documentation."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts.check_docs import check_repository


@pytest.fixture
def documentation_repository(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/README.md").write_text("# Documentation\n", encoding="utf-8")
    (tmp_path / ".gitignore").write_text(
        "/reviews/\n/review-notes/\n/.local-notes/\n/release-acceptance.md\n/docs/local-only.md\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    return tmp_path


@pytest.mark.parametrize(
    "relative",
    [
        "AGENTS.md",
        "reviews/audit.md",
        "review-notes/screenshot.png",
        ".local-notes/result.json",
        "release-acceptance.md",
        "docs/development/from-source.md",
        "docs/plans/implementation.md",
        "docs/research/measurements.json",
        "docs/reports/acceptance.png",
        "examples/reviews/audit.md",
        "component/docs/plans/internal.md",
        "examples/REVIEW-NOTES/capture.png",
        "examples/agents.md",
    ],
)
def test_force_added_internal_material_is_rejected(
    documentation_repository: Path, relative: str
) -> None:
    path = documentation_repository / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"local evidence")
    subprocess.run(["git", "add", "--force", relative], cwd=documentation_repository, check=True)

    errors = check_repository(documentation_repository)

    assert any(f"internal material must remain untracked: {relative}" in error for error in errors)


def test_ignored_local_notes_do_not_need_public_index_entries(
    documentation_repository: Path,
) -> None:
    (documentation_repository / "docs/local-only.md").write_text(
        "# Local record\n", encoding="utf-8"
    )
    (documentation_repository / "review-notes").mkdir()
    (documentation_repository / "review-notes/result.md").write_text(
        "# Local result\n", encoding="utf-8"
    )

    assert check_repository(documentation_repository) == []


def test_public_link_to_private_evidence_is_rejected(documentation_repository: Path) -> None:
    (documentation_repository / "review-notes").mkdir()
    (documentation_repository / "review-notes/result.md").write_text(
        "# Local result\n", encoding="utf-8"
    )
    (documentation_repository / "docs/README.md").write_text(
        "# Documentation\n\n[Evidence](../review-notes/result.md)\n", encoding="utf-8"
    )

    errors = check_repository(documentation_repository)

    assert any("internal material is not a public link target" in error for error in errors)


def test_public_link_to_other_ignored_markdown_is_rejected(documentation_repository: Path) -> None:
    (documentation_repository / "docs/local-only.md").write_text(
        "# Local record\n", encoding="utf-8"
    )
    (documentation_repository / "docs/README.md").write_text(
        "# Documentation\n\n[Local record](local-only.md)\n", encoding="utf-8"
    )

    errors = check_repository(documentation_repository)

    assert any("Markdown link target is not public" in error for error in errors)


def test_public_guidance_and_repository_links_are_allowed(documentation_repository: Path) -> None:
    (documentation_repository / "docs/guide.md").write_text("# Guide\n", encoding="utf-8")
    (documentation_repository / "docs/README.md").write_text(
        "# Documentation\n\n[Guide](guide.md#guide) · [Repository](../)\n", encoding="utf-8"
    )

    assert check_repository(documentation_repository) == []


def test_public_workstation_file_links_are_rejected(documentation_repository: Path) -> None:
    (documentation_repository / "docs/README.md").write_text(
        "# Documentation\n\n[Local report](file:///home/example/private-report.md)\n",
        encoding="utf-8",
    )
    assert any(
        "local workstation file links are not public documentation" in error
        for error in check_repository(documentation_repository)
    )


def test_package_pages_need_addresses_that_work_on_pypi(
    documentation_repository: Path,
) -> None:
    page = documentation_repository / "README.md"
    page.write_text("# Pandrator\n\n[Guides](docs/README.md)\n", encoding="utf-8")
    assert any(
        "README.md: docs/README.md: this page is also shown on PyPI" in error
        for error in check_repository(documentation_repository)
    )

    page.write_text(
        "# Pandrator\n\n[Help](#pandrator) · [Guides]"
        "(https://github.com/lukaszliniewicz/Pandrator/blob/main/docs/README.md#documentation)\n",
        encoding="utf-8",
    )
    assert check_repository(documentation_repository) == []


def test_addresses_of_our_own_pages_are_checked_like_paths(
    documentation_repository: Path,
) -> None:
    (documentation_repository / "docs/README.md").write_text(
        "# Documentation\n\n"
        "[Gone](https://github.com/lukaszliniewicz/Pandrator/blob/main/docs/gone.md)\n"
        "[Moved](https://github.com/lukaszliniewicz/Pandrator/blob/main/docs/README.md#moved)\n",
        encoding="utf-8",
    )

    errors = check_repository(documentation_repository)

    assert any("missing local link target" in error and "gone.md" in error for error in errors)
    assert any("missing heading fragment" in error and "#moved" in error for error in errors)
