"""Corrected words go into the rows that show a sentence; the rows stay as they are."""

from __future__ import annotations

import random

import pytest

from pandrator.logic.dubbing.corrected_rows import correct_rows
from pandrator.logic.dubbing.text_units import join_fragments

ROWS = ["Good\nevening and welcome.", "Tonight we talk about bees.\nMy guest keeps", "forty hives."]
TEXT = ["Good evening and welcome.", "Tonight we talk about bees.", "My guest keeps forty hives."]


def _corrected(new: dict[int, str], rows=ROWS, text=TEXT):
    return correct_rows(rows, text, [new.get(index, old) for index, old in enumerate(text)])


@pytest.mark.parametrize(
    ("new", "rows"),
    [
        ({2: "My guest keeps 40 hives."}, [ROWS[0], ROWS[1], "40 hives."]),
        (
            {2: "My guest, Ann, keeps forty hives."},
            [ROWS[0], "Tonight we talk about bees.\nMy guest, Ann, keeps", ROWS[2]],
        ),
        ({0: "Good evening, and welcome!"}, ["Good\nevening, and welcome!", ROWS[1], ROWS[2]]),
        ({0: "A very good evening and welcome."}, ["A very good\nevening and welcome.", *ROWS[1:]]),
        ({2: "She keeps hives."}, [ROWS[0], "Tonight we talk about bees.\nShe keeps", "hives."]),
        ({1: "We talk about bees."}, [ROWS[0], "We talk about bees.\nMy guest keeps", ROWS[2]]),
    ],
)
def test_only_the_changed_words_are_replaced(new, rows):
    assert [row.text for row in _corrected(new) or ()] == rows


def test_each_row_says_which_sentences_it_shows():
    corrected = _corrected({2: "My guest keeps 40 hives."})
    assert corrected is not None
    assert [row.passages for row in corrected] == [None, None, (2,)]
    corrected = _corrected({1: "Bees are our subject tonight."})
    assert corrected is not None
    assert corrected[1].passages == (1, 2)


def test_a_row_of_which_nothing_is_left_is_empty():
    corrected = correct_rows(["Well,", "come in."], ["Well, come in."], ["Come in."])
    assert corrected is not None
    assert [row.text for row in corrected if row.text] == ["Come in."]


def test_writing_without_spaces_keeps_its_rows():
    corrected = correct_rows(
        ["今日は蜂の", "話です。"], ["今日は蜂の話です。"], ["今日は猫の話です。"]
    )
    assert corrected is not None
    assert [row.text for row in corrected] == ["今日は猫の", "話です。"]


def test_rows_that_show_something_else_are_left_to_the_composer():
    assert (
        correct_rows(["Something else."], ["My guest keeps bees."], ["My guest keeps 40."]) is None
    )


def test_after_any_correction_the_rows_say_what_the_sentences_say():
    """The same words in the same order, with no space or line lost or added."""
    choose = random.Random(5)
    for _ in range(400):
        number = choose.randrange(3)
        words = TEXT[number].split()
        for _change in range(choose.randint(1, 4)):
            at = choose.randrange(len(words))
            match choose.randrange(3):
                case 0:
                    words[at] = choose.choice(["new,", "Words", "ännu"])
                case 1:
                    words.insert(at, choose.choice(["added", "and-more"]))
                case _ if len(words) > 1:
                    del words[at]
        new = [" ".join(words) if index == number else old for index, old in enumerate(TEXT)]
        corrected = correct_rows(ROWS, TEXT, new)
        assert corrected is not None
        texts = [row.text for row in corrected if row.text]
        assert join_fragments(" ".join(text.split()) for text in texts) == " ".join(new)
        assert all("\n\n" not in text and text == text.strip() for text in texts)


@pytest.mark.parametrize(
    ("row", "old", "new", "corrected"),
    [
        ("ฉันรักแมว", "ฉันรักแมว", "ฉันรักแมวดำ", "ฉันรักแมวดำ"),
        ("ฉันรักแมว", "ฉันรักแมว", "วันนี้ ฉันรักแมว", "วันนี้ ฉันรักแมว"),
        (
            "今日は蜂の\n話です。",
            "今日は蜂の話です。",
            "今日は蜜蜂の話です。",
            "今日は蜜蜂の\n話です。",
        ),
        (
            "Il y a 1\u202f000 ruches",
            "Il y a 1\u202f000 ruches",
            "Il y a 2\u202f000 ruches ici",
            None,
        ),
    ],
    ids=["Thai", "a Thai phrase", "Japanese", "a narrow space"],
)
def test_added_words_bring_their_own_spaces(row, old, new, corrected):
    result = correct_rows([row], [old], [new])
    assert result is not None
    assert result[0].text == (corrected or new)


def test_line_breaks_that_a_sentence_was_saved_with_do_not_confuse_its_words():
    text = "「Yes!」\n「No!」"
    result = correct_rows([text], [text], ["「Yes!」\n「Maybe!」"])
    assert result is not None
    assert result[0].text == "「Yes!」\n「Maybe!」"


@pytest.mark.parametrize(
    ("rows", "old", "new", "corrected"),
    [
        (["ฉันรักแมว"], "ฉันรักแมว", "ฉัน รักแมว", ["ฉัน รักแมว"]),
        (["ฉัน รักแมว"], "ฉัน รักแมว", "ฉันรักแมว", ["ฉันรักแมว"]),
        (["ฉัน\nรัก", "แมว"], "ฉันรักแมว", "ฉัน รัก แมว", ["ฉัน\nรัก", "แมว"]),
        (["สวัสดี"], "สวัสดี", "กขค งจ", ["กขค งจ"]),
        (["大 阪府"], "大 阪府", "東京都", ["東京都"]),
        (["a b c"], "a b c", "x y\u202fz", ["x y\u202fz"]),
        (["w a b"], "w a b", "w\u202fx", ["w\u202fx"]),
        (["東 京 大"], "東 京 大", "東大", ["東大"]),
        (["1\u202f000", "ruches"], "1\u202f000 ruches", "ruches", ["", "ruches"]),
        (["1\u202f000 ruches"], "1\u202f000 ruches", "000 ruches", ["000 ruches"]),
        (["1 000 ruches"], "1 000 ruches", "1\u202f000 ruches", ["1\u202f000 ruches"]),
    ],
    ids=[
        "a space more",
        "a space less",
        "at a line break",
        "in a new word",
        "gone in a new word",
        "a narrow space in new words",
        "fewer words",
        "a word less in Japanese",
        "a whole row less",
        "half a number less",
        "a narrow space",
    ],
)
def test_a_correction_of_nothing_but_spaces_arrives(rows, old, new, corrected):
    result = correct_rows(rows, [old], [new])
    assert result is not None
    assert [row.text for row in result] == corrected
