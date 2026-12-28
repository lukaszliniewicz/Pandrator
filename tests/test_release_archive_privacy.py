from pathlib import Path

import pytest

from scripts import audit_python_distributions as auditor

PRIVATE_PATHS = (
    "web/node_modules/fixture/index.js",
    "web/.svelte-kit/output/server.js",
    ".vite/deps/_metadata.json",
    "web/playwright-report/index.html",
    "web/test-results/trace.zip",
    ".local-notes/local-review.md",
    "review-notes/fixture.png",
    "reviews/result.json",
    "AGENTS.md",
    "release-acceptance.md",
    "docs/development/from-source.md",
    "docs/plans/local-plan.md",
    "docs/research/measurements.json",
    "docs/reports/acceptance.png",
    ".env",
    ".env.example",
    "runtime/.env.local",
    "tmp/local-evaluation.json",
    "__pycache__/code.pyc",
    "backend_architecture.md",
    "implementation-plan.md",
    "docs/qualification/result.md",
)


@pytest.mark.parametrize("relative_path", PRIVATE_PATHS)
def test_shared_predicate_rejects_private_members_at_any_depth(relative_path: str) -> None:
    for prefix in ("", "Pandrator/", "package/nested/"):
        name = f"{prefix}{relative_path}"
        assert auditor.is_private_archive_member(name)
        assert auditor.is_private_archive_member(name.upper().replace("/", "\\"))
        with pytest.raises(ValueError, match="rejected archive members"):
            auditor.validate_members(Path("fixture.whl"), [name])


@pytest.mark.parametrize("name", ("/absolute/code.py", "../code.py", "a/../code.py"))
def test_shared_predicate_preserves_unsafe_path_rejection(name: str) -> None:
    assert auditor.is_private_archive_member(name)


def test_distribution_audit_keeps_public_documentation() -> None:
    auditor.validate_members(
        Path("pandrator-0.11.0.tar.gz"),
        [
            "pandrator-0.11.0/docs/guides/pronunciation-and-speech.md",
            "pandrator-0.11.0/docs/release-notes-0.11.0.md",
            "pandrator-0.11.0/docs/reference/subtitle-pipeline.md",
        ],
    )
