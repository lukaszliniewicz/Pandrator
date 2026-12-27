from __future__ import annotations

import os
import tomllib

import pytest

from pandrator_manager.components.runtime_bootstrap import (
    KOKORO_MANIFEST_NAME,
    KOKORO_RUNNER_NAME,
    generated_runtime_files,
)


@pytest.fixture
def runner(tmp_path, monkeypatch):
    """The functions of the script that starts Kokoro in its own environment."""

    monkeypatch.setenv("PANDRATOR_KOKORO_STATE_DIR", str(tmp_path / "state"))
    path = tmp_path / KOKORO_RUNNER_NAME
    names = {"__name__": "kokoro_runner", "__file__": str(path)}
    source = generated_runtime_files("kokoro")[KOKORO_RUNNER_NAME]
    exec(compile(source, str(path), "exec"), names)
    return names


def _data(folder):
    folder.mkdir(parents=True)
    for name in ("phontab", "phondata", "phonindex"):
        (folder / name).write_text(name, encoding="ascii")
    return folder


def test_espeak_gets_a_copy_of_its_data_when_the_path_is_too_long(runner, tmp_path):
    limit = runner["ESPEAK_PATH_LIMIT"] = len(os.fsencode(tmp_path)) + 40
    near = _data(tmp_path / "espeak-ng-data")
    far = _data(tmp_path / "environment" / ("x" * 30) / "espeak-ng-data")
    open_data = runner["_espeak_data_it_can_open"]

    assert open_data(near) == near
    copy = open_data(far)
    assert copy == tmp_path / "state" / "espeak-ng-data"
    assert len(os.fsencode(copy)) < limit <= len(os.fsencode(far))
    assert (copy / "phontab").read_text(encoding="ascii") == "phontab"
    # A copy that was cut short is made again, a complete one is kept.
    (copy / "phondata").unlink()
    assert (open_data(far) / "phondata").is_file()
    (copy / "phontab").write_text("kept", encoding="ascii")
    assert (open_data(far) / "phontab").read_text(encoding="ascii") == "kept"


def test_a_folder_too_deep_for_espeak_is_named(runner, tmp_path):
    runner["ESPEAK_PATH_LIMIT"] = 5
    with pytest.raises(RuntimeError, match="shorter path"):
        runner["_espeak_data_it_can_open"](_data(tmp_path / "espeak-ng-data"))


def test_linux_brings_the_compiler_that_japanese_needs():
    manifest = tomllib.loads(generated_runtime_files("kokoro")[KOKORO_MANIFEST_NAME])
    assert set(manifest["target"]["linux-64"]["dependencies"]) == {"cxx-compiler", "make"}
