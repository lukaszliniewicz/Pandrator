"""Where the command-line program is found and what it is told to run on."""

import json
import os
from pathlib import Path

import pytest

from pandrator.logic import audio_cpp_assets, audio_cpp_cli
from pandrator.logic.dubbing import qwen_alignment

pytestmark = pytest.mark.skipif(os.name == "nt", reason="shell-script stand-ins")


def _program(path: Path, backends: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\nprintf 'audio.cpp 0.9.9\\nbackends: {backends}\\n'\n")
    path.chmod(0o755)
    return path


def test_both_resolvers_look_in_the_cli_folder_after_the_slot_root(tmp_path, monkeypatch):
    slot = tmp_path / "slot"
    pointer = tmp_path / "Pandrator/services/audio_cpp/current.json"
    pointer.parent.mkdir(parents=True)
    pointer.write_text(json.dumps({"path": str(slot)}))
    monkeypatch.setenv("PANDRATOR_WORKSPACE", str(tmp_path))
    monkeypatch.delenv("AUDIO_CPP_CLI", raising=False)
    nested = _program(slot / "cli" / "audiocpp_cli", "cpu,vulkan")

    assert audio_cpp_assets.resolve_executable({}) == nested.resolve()
    assert qwen_alignment.resolve_executable({}) == nested.resolve()

    root = _program(slot / "audiocpp_cli", "cpu,cuda")
    assert audio_cpp_assets.resolve_executable({}) == root.resolve()
    assert qwen_alignment.resolve_executable({}) == root.resolve()


def test_cuda_becomes_best_only_for_a_program_without_it(tmp_path):
    without = _program(tmp_path / "without", "cpu,vulkan")
    with_cuda = _program(tmp_path / "with", "cpu,cuda")
    assert audio_cpp_cli.usable_backend(without, "cuda") == "best"
    assert audio_cpp_cli.usable_backend(without, "vulkan") == "vulkan"
    assert audio_cpp_cli.usable_backend(with_cuda, "cuda") == "cuda"
    # A program that does not say is left to refuse for itself.
    assert audio_cpp_cli.usable_backend(tmp_path / "missing", "cuda") == "cuda"
