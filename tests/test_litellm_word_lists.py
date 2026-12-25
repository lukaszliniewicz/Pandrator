import hashlib
import sys
from types import SimpleNamespace

import pytest

from pandrator.logic import litellm_word_lists

NAME = hashlib.sha1(b"https://example.invalid/list.tiktoken").hexdigest()
LIST = b"IQ== 0\nIg== 1\nIw== 2\n"


@pytest.fixture
def lists(tmp_path, monkeypatch):
    directory = tmp_path / "litellm" / "litellm_core_utils" / "tokenizers"
    directory.mkdir(parents=True)
    monkeypatch.setattr(
        litellm_word_lists,
        "find_spec",
        lambda _name: SimpleNamespace(submodule_search_locations=[str(tmp_path / "litellm")]),
    )
    monkeypatch.delitem(sys.modules, "litellm", raising=False)
    return directory


def test_windows_line_ends_are_undone_and_other_files_are_left(lists):
    (lists / NAME).write_bytes(LIST.replace(b"\n", b"\r\n"))
    (lists / "anthropic_tokenizer.json").write_bytes(b"{\r\n}")

    litellm_word_lists.restore_litellm_word_lists()

    assert (lists / NAME).read_bytes() == LIST
    assert (lists / "anthropic_tokenizer.json").read_bytes() == b"{\r\n}"
    assert len(list(lists.iterdir())) == 2


def test_a_correct_list_is_not_written(lists, monkeypatch):
    (lists / NAME).write_bytes(LIST)
    monkeypatch.setattr(
        litellm_word_lists.os, "replace", lambda *_: pytest.fail("The list was written.")
    )

    litellm_word_lists.restore_litellm_word_lists()

    assert (lists / NAME).read_bytes() == LIST


def test_a_list_in_use_is_left_and_tried_again_later(lists, monkeypatch, caplog):
    other = NAME[::-1]
    changed = LIST.replace(b"\n", b"\r\n")
    for name in (NAME, other):
        (lists / name).write_bytes(changed)
    # The one in use comes first, so that stopping there would show.
    monkeypatch.setattr(
        litellm_word_lists, "_word_lists", lambda: [lists / NAME, lists / other]
    )
    replace = litellm_word_lists.os.replace

    def refuse_one(source, target):
        if target.name == NAME:
            raise PermissionError("in use")
        replace(source, target)

    monkeypatch.setattr(litellm_word_lists.os, "replace", refuse_one)
    litellm_word_lists.restore_litellm_word_lists()

    assert (lists / NAME).read_bytes() == changed
    assert (lists / other).read_bytes() == LIST
    assert len(list(lists.iterdir())) == 2
    assert "in use" in caplog.text

    monkeypatch.setattr(litellm_word_lists.os, "replace", replace)
    litellm_word_lists.restore_litellm_word_lists()

    assert (lists / NAME).read_bytes() == LIST


def test_nothing_is_looked_up_once_litellm_is_loaded(lists, monkeypatch):
    monkeypatch.setitem(sys.modules, "litellm", SimpleNamespace())
    monkeypatch.setattr(
        litellm_word_lists, "find_spec", lambda _name: pytest.fail("The lists were looked up.")
    )
    litellm_word_lists.restore_litellm_word_lists()


def test_a_missing_litellm_is_no_error(lists, monkeypatch):
    monkeypatch.setattr(litellm_word_lists, "find_spec", lambda _name: None)
    litellm_word_lists.restore_litellm_word_lists()


def test_a_folder_that_cannot_be_read_does_not_stop_the_import(lists, monkeypatch, caplog):
    def refuse(_path):
        raise PermissionError("no access")

    monkeypatch.setattr(litellm_word_lists.Path, "iterdir", refuse)
    litellm_word_lists.restore_litellm_word_lists()
    assert "no access" in caplog.text
