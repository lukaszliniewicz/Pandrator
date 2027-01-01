"""A stand-in for the model that finds sentences, as if it had been fetched.

An installation in a test ends with fetching it from Hugging Face otherwise:
ten to thirty seconds for each test, and a test that needs the internet.
"""

from __future__ import annotations

from pathlib import Path

from pandrator_manager.components.builtin import SENTENCE_MODEL_FILES
from pandrator_manager.context import WorkspaceLayout


def have_sentence_model(layout: WorkspaceLayout) -> Path:
    cache = layout.cache / "huggingface" / "hub"
    for repository, filename, revision, _size in SENTENCE_MODEL_FILES:
        folder = cache / ("models--" + repository.replace("/", "--")) / "snapshots" / revision
        folder.mkdir(parents=True, exist_ok=True)
        (folder / filename).write_bytes(b"x")
    return cache
