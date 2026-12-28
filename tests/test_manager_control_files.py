"""The file helpers that updating and removing the Manager share."""

from __future__ import annotations

import os
import stat
from types import SimpleNamespace

import pytest

from pandrator_manager import control_files
from pandrator_manager.failures import explain


@pytest.mark.parametrize(
    ("mode", "tag", "redirected"),
    (
        (stat.S_IFDIR, 0xA0000003, True),  # a junction
        (stat.S_IFLNK, 0xA000000C, True),  # a symbolic link
        (stat.S_IFDIR, 0x9000601A, False),  # a folder in OneDrive
        (stat.S_IFREG, 0, False),
    ),
)
def test_only_links_and_junctions_lead_somewhere_else(
    tmp_path, monkeypatch, mode, tag, redirected
):
    # Every one of these but the last has the reparse attribute on Windows.
    found = SimpleNamespace(st_mode=mode, st_reparse_tag=tag, st_file_attributes=0x400)
    monkeypatch.setattr(control_files.os, "lstat", lambda _path: found)
    assert control_files.is_link_or_junction(tmp_path) is redirected


@pytest.mark.skipif(os.name == "nt", reason="needs the right to make links")
def test_removing_a_link_leaves_what_it_points_to(tmp_path):
    kept = tmp_path / "kept"
    kept.mkdir()
    (kept / "book.txt").write_text("text")
    link = tmp_path / "link"
    link.symlink_to(kept, target_is_directory=True)
    with pytest.raises(OSError):
        control_files.remove_tree(link, attempts=1)
    assert link.is_symlink()
    assert (kept / "book.txt").is_file()


@pytest.mark.skipif(os.name != "nt", reason="only Windows refuses this")
def test_a_file_held_by_another_program_is_a_permission_error(tmp_path):
    source, held = tmp_path / "new.json", tmp_path / "current.json"
    source.write_text("new")
    held.write_text("old")
    with held.open(), pytest.raises(PermissionError) as refused:
        control_files.durable_replace(source, held)
    assert refused.value.winerror in {5, 32}
    assert explain(refused.value, folder=tmp_path).retry is True
