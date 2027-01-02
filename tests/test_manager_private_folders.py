"""Folders of a Manager that once ran as administrator stay open to the same person."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from pandrator_manager import control_files
from pandrator_manager.context import WorkspaceLayout
from pandrator_manager.environments import temporary


def test_a_new_folder_is_given_to_the_person_and_an_old_one_is_left_alone(tmp_path):
    with mock.patch.object(control_files, "protect_path") as protect:
        control_files.make_private_directory(tmp_path / "one" / "two")
        control_files.make_private_directory(tmp_path / "one" / "two")
    protect.assert_called_once_with(tmp_path / "one" / "two", directory=True)

    (tmp_path / "file").write_text("")
    with pytest.raises(FileExistsError):
        control_files.make_private_directory(tmp_path / "file")


def test_a_folder_that_could_not_be_given_to_the_person_is_not_left(tmp_path):
    with (
        mock.patch.object(control_files, "protect_path", side_effect=RuntimeError("no")),
        pytest.raises(RuntimeError),
    ):
        control_files.make_private_directory(tmp_path / "private")
    assert not (tmp_path / "private").exists()


@pytest.mark.skipif(os.name != "nt", reason="access lists of Windows")
def test_windows_names_the_person_and_not_the_owner(tmp_path):
    folder = tmp_path / "private"
    control_files.make_private_directory(folder)
    said = subprocess.run(
        ["icacls", str(folder)], capture_output=True, text=True, check=True, errors="replace"
    ).stdout
    assert os.environ["USERNAME"].casefold() in said.casefold()
    assert "OWNER RIGHTS" not in said


def test_a_manager_that_runs_as_administrator_mends_the_folder(tmp_path):
    layout = WorkspaceLayout.from_value(tmp_path / "workspace")
    root = temporary.temporary_root(layout)
    root.mkdir(parents=True)
    with mock.patch.object(temporary, "protect_path") as protect:
        folder = temporary._new_process_folder(layout)
    protect.assert_called_once_with(root, directory=True)
    assert folder.parent == root


def test_who_may_not_write_there_is_told_what_to_do(tmp_path):
    layout = WorkspaceLayout.from_value(tmp_path / "workspace")
    root = temporary.temporary_root(layout)
    root.mkdir(parents=True)

    def refuse(path: Path) -> None:
        if path != root:
            raise PermissionError(13, "Access is denied")

    with (
        mock.patch.object(temporary, "protect_path", side_effect=RuntimeError("not yours")),
        mock.patch.object(temporary, "make_private_directory", side_effect=refuse),
        pytest.raises(PermissionError, match="Run as administrator") as refused,
    ):
        temporary._new_process_folder(layout)
    assert refused.value.filename == str(root)


def test_the_clean_up_before_it_does_not_stand_in_the_way(tmp_path, monkeypatch):
    """It looks into the folder first, and may not either."""
    layout = WorkspaceLayout.from_value(tmp_path / "workspace")
    root = temporary.temporary_root(layout)
    root.mkdir(parents=True)
    listed = Path.iterdir

    def refuse(path: Path):
        if path == root:
            raise PermissionError(13, "Access is denied")
        return listed(path)

    monkeypatch.setattr(Path, "iterdir", refuse)
    monkeypatch.setattr(temporary.sys, "frozen", True, raising=False)
    with (
        mock.patch.object(temporary, "protect_path", side_effect=RuntimeError("not yours")),
        mock.patch.object(temporary, "make_private_directory") as make,
        pytest.raises(PermissionError, match="Run as administrator"),
    ):
        make.side_effect = [None, PermissionError(13, "Access is denied")]
        temporary.packaged_process_environment(layout, {})
