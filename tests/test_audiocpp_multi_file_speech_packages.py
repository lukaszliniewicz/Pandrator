"""Reviewed sibling-GGUF speech layouts: ZONOS2, ZONOS3 and LFM3-Audio."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from pandrator.logic import audio_cpp_catalogue
from pandrator.logic.audio_cpp_catalogue import inventory, package_metadata
from pandrator_manager.audio_cpp_inventory import (
    MULTI_FILE_SPEECH_LAYOUTS,
    InventoryError,
    _parse_package,
    load_audio_cpp_packages,
)
from pandrator_manager.components.audiocpp import SUPPORTED_MODEL_IDS

REVISION = "2" * 40
FAMILIES = {
    family: {"id": family, "tasks": ["tts", "clone"]}
    for family in ("zonos2", "zonos3", "lfm3_audio", "ordinary")
}


def _row(package_id: str, files: list[str]) -> dict[str, Any]:
    family = MULTI_FILE_SPEECH_LAYOUTS[package_id][0]
    return {
        "id": package_id,
        "family": family,
        "format": "gguf",
        "target_directory": f"{family}-dir",
        "strip_prefix": "",
        "files": list(files),
        "download": {"kind": "huggingface_snapshot", "repo": "fixture/multi", "revision": "main"},
        "availability": {"verified": True, "missing_files": []},
        "weight_manifest": {
            "repository": "fixture/multi",
            "revision": REVISION,
            "files": [
                {
                    "path": path,
                    "source_path": path,
                    "sha256": hashlib.sha256(path.encode()).hexdigest(),
                    "size": len(path),
                }
                for path in files
            ],
        },
    }


def _write(tmp_path: Path, row: dict[str, Any]) -> Path:
    path = tmp_path / "inventory.json"
    path.write_text(
        json.dumps({"families": list(FAMILIES.values()), "packages": [row]}), encoding="utf-8"
    )
    return path


@pytest.mark.parametrize("package_id", sorted(MULTI_FILE_SPEECH_LAYOUTS))
def test_reviewed_layout_installs_and_points_the_server_at_its_backbone(tmp_path, package_id):
    family, files = MULTI_FILE_SPEECH_LAYOUTS[package_id]
    # Listed backbone last: the start file is chosen by name, not by position.
    shuffled = [*files[1:], files[0]]
    (package,) = load_audio_cpp_packages(_write(tmp_path, _row(package_id, shuffled)))

    assert package.family == family
    assert set(package.files) == set(files)
    assert package.config_path == f"models/{family}-dir/{files[0]}"


@pytest.mark.parametrize(
    "mutation", ["missing_sibling", "extra_gguf", "unknown_id", "wrong_family"]
)
@pytest.mark.parametrize("package_id", ["zonos2_q8_0", "zonos3_mini_ptq", "lfm3_audio_2b_q4_0"])
def test_only_the_exact_reviewed_file_set_is_installable(tmp_path, package_id, mutation):
    files = list(MULTI_FILE_SPEECH_LAYOUTS[package_id][1])
    row = _row(package_id, files)
    if mutation == "missing_sibling":
        row = _row(package_id, files[:-1])
    elif mutation == "extra_gguf":
        row = _row(package_id, [*files, "extra.gguf"])
    elif mutation == "unknown_id":
        row["id"] = f"{package_id}_unreviewed"
    elif mutation == "wrong_family":
        row["family"] = "ordinary"

    with pytest.raises(InventoryError, match="reviewed .* layout|multiple GGUF"):
        _parse_package(row, FAMILIES)
    assert load_audio_cpp_packages(_write(tmp_path, row)) == ()


def test_app_and_manager_agree_on_which_speech_packages_install():
    # The app keeps its own copy of the reviewed layouts; a drift would offer
    # an install the Manager refuses, or hide one it would perform.
    assert audio_cpp_catalogue._MULTI_FILE_SPEECH_LAYOUTS == MULTI_FILE_SPEECH_LAYOUTS
    supported = set(SUPPORTED_MODEL_IDS)
    for row in inventory()["packages"]:
        metadata = package_metadata(row["id"])
        if metadata["entry_role"] != "model":
            continue
        if metadata["pandrator_features"].get("speech_generation") != "request_supported":
            continue
        status = metadata["package_availability"]["status"]
        if status == "installable":
            assert row["id"] in supported, row["id"]
        elif row["id"] in supported:
            assert status == "manual_setup", (row["id"], status)
    for package_id in MULTI_FILE_SPEECH_LAYOUTS:
        assert package_id in supported
        assert package_metadata(package_id)["package_availability"]["status"] == "installable"
