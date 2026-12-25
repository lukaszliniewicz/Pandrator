import hashlib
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
    litellm_word_lists.restore_litellm_word_lists.cache_clear()
    yield directory
    litellm_word_lists.restore_litellm_word_lists.cache_clear()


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


def test_a_list_in_use_is_left_to_tiktoken(lists, monkeypatch, caplog):
    changed = LIST.replace(b"\n", b"\r\n")
    (lists / NAME).write_bytes(changed)

    def refuse(*_args):
        raise PermissionError("in use")

    monkeypatch.setattr(litellm_word_lists.os, "replace", refuse)

    litellm_word_lists.restore_litellm_word_lists()

    assert [path.name for path in lists.iterdir()] == [NAME]
    assert (lists / NAME).read_bytes() == changed
    assert "in use" in caplog.text


def test_a_missing_litellm_is_no_error(monkeypatch):
    monkeypatch.setattr(litellm_word_lists, "find_spec", lambda _name: None)
    litellm_word_lists.restore_litellm_word_lists.cache_clear()
    litellm_word_lists.restore_litellm_word_lists()
    litellm_word_lists.restore_litellm_word_lists.cache_clear()
