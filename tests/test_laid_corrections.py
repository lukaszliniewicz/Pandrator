"""Corrections of several people come together in one text."""

from __future__ import annotations

from itertools import permutations

import pytest

from pandrator.logic.dubbing.laid_corrections import BothChanged, counterparts, lay_corrections

TEXT = [
    "Good evening and welcome.",
    "Tonight we talk about bees.",
    "Yes.",
    "My guest keeps forty hives.",
    "Yes.",
    "He has done so since 1994.",
]


def _with(**changes):
    return [changes.get(f"at{index}", text) for index, text in enumerate(TEXT)]


def test_corrections_are_taken_over_where_nobody_else_changed_anything():
    present = ["An opening nobody had seen.", *_with(at1="Tonight we speak about bees.")]
    laid = lay_corrections(TEXT, present, {0: "Good evening, and welcome.", 4: "Yes, indeed."})
    assert laid.texts == {1: "Good evening, and welcome.", 5: "Yes, indeed."}
    assert not laid.both_changed
    assert not laid.already_there


def test_the_same_correction_twice_is_there_already():
    better = "He has done so since 1984."
    laid = lay_corrections(TEXT, _with(at5="He has done\nso since 1984."), {5: better})
    assert laid.already_there == [5]
    assert not laid.texts
    assert not laid.both_changed


def test_two_different_corrections_of_one_sentence_wait_for_a_person_and_hold_nothing_up():
    laid = lay_corrections(
        TEXT,
        _with(at3="My guest keeps fifty hives."),
        {3: "My guest looks after forty hives.", 5: "He has done so since 1984."},
    )
    assert laid.both_changed == [BothChanged(3, (3,))]
    assert laid.texts == {5: "He has done so since 1984."}


def test_a_sentence_written_anew_is_found_where_it_stood():
    present = _with(at3="Something else altogether.")
    laid = lay_corrections(TEXT, present, {3: "My guest keeps 40 hives."})
    assert laid.both_changed == [BothChanged(3, (3,))]


@pytest.mark.parametrize(
    ("present", "places"),
    [
        ([*TEXT[:3], *TEXT[4:]], ()),
        ([*TEXT[:3], "My guest keeps", "forty hives.", *TEXT[4:]], (3, 4)),
        (
            [TEXT[0], "Tonight we talk about bees. Yes. My guest keeps forty hives.", *TEXT[4:]],
            (1,),
        ),
    ],
    ids=["deleted", "divided", "joined"],
)
def test_a_sentence_that_was_deleted_divided_or_joined_waits_for_a_person(present, places):
    laid = lay_corrections(TEXT, present, {3: "My guest keeps 40 hives."})
    assert laid.both_changed == [BothChanged(3, places)]
    assert not laid.texts


def test_the_order_in_which_hand_ins_are_taken_over_does_not_matter():
    hand_ins = [
        {0: "Good evening, and welcome.", 2: "Yes!"},
        {1: "Tonight we speak of bees."},
        {4: "Yes, he does.", 5: "He has done so since 1984."},
    ]
    results = set()
    for order in permutations(hand_ins):
        present = list(TEXT)
        for hand_in in order:
            laid = lay_corrections(TEXT, present, hand_in)
            assert not laid.both_changed
            for place, text in laid.texts.items():
                present[place] = text
        results.add(tuple(present))
    assert results == {
        (
            "Good evening, and welcome.",
            "Tonight we speak of bees.",
            "Yes!",
            "My guest keeps forty hives.",
            "Yes, he does.",
            "He has done so since 1984.",
        )
    }


def test_unchanged_texts_find_themselves_even_when_sentences_repeat():
    assert counterparts(TEXT, TEXT) == {index: (index,) for index in range(len(TEXT))}
