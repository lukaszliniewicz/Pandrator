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
    # The copy follows its source, and one that was cut short is completed.
    (copy / "phondata").unlink()
    (far / "phontab").write_text("newer", encoding="ascii")
    assert (open_data(far) / "phontab").read_text(encoding="ascii") == "newer"
    assert (copy / "phondata").is_file()


def test_a_folder_too_deep_for_espeak_is_named(runner, tmp_path):
    runner["ESPEAK_PATH_LIMIT"] = 5
    with pytest.raises(RuntimeError, match="shorter path"):
        runner["_espeak_data_it_can_open"](_data(tmp_path / "espeak-ng-data"))


def test_linux_brings_the_compiler_that_japanese_needs():
    manifest = tomllib.loads(generated_runtime_files("kokoro")[KOKORO_MANIFEST_NAME])
    assert set(manifest["target"]["linux-64"]["dependencies"]) == {"cxx-compiler", "make"}


def test_japanese_gets_a_dictionary_that_is_really_there(runner, monkeypatch):
    """`unidic` comes without its dictionary, and hides one that is installed."""

    commands: list[list[str]] = []
    runner["_run"] = lambda command: commands.append(command[3:])
    runner["ROOT"].joinpath("pyproject.toml").write_text("", encoding="utf-8")
    before = runner["_fingerprint"]("cpu")
    runner["_install"]("cpu", before)

    names = [" ".join(command) for command in commands]
    application = next(i for i, name in enumerate(names) if "--editable" in name)
    assert names[application + 1 :] == [
        "uninstall --yes unidic",
        f"install {runner['JAPANESE_DICTIONARY']}",
    ]
    # An installation made without it is completed at its next start.
    runner["JAPANESE_DICTIONARY"] = "another"
    assert runner["_fingerprint"]("cpu") != before
