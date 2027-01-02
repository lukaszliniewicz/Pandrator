"""Corrections of several people come together in one text."""

from __future__ import annotations

from itertools import permutations

import pytest

from pandrator.logic.dubbing.laid_corrections import BothChanged, counterparts, lay_corrections
from pandrator.web.public_links.laid_hand_in import lay_hand_in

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
    assert laid.places == {0: 1, 4: 5}
    assert not laid.both_changed
    assert not laid.already_there


def test_the_same_correction_twice_is_there_already():
    better = "He has done so since 1984."
    laid = lay_corrections(TEXT, _with(at5="He has done\nso since 1984."), {5: better})
    assert laid.already_there == {5: 5}
    assert not laid.places
    assert not laid.both_changed


def test_two_different_corrections_of_one_sentence_wait_for_a_person_and_hold_nothing_up():
    laid = lay_corrections(
        TEXT,
        _with(at3="My guest keeps fifty hives."),
        {3: "My guest looks after forty hives.", 5: "He has done so since 1984."},
    )
    assert laid.both_changed == [BothChanged(3, (3,), can_be_replaced=True)]
    assert laid.places == {5: 5}


def test_a_sentence_written_anew_is_found_where_it_stood():
    present = _with(at3="Something else altogether.")
    laid = lay_corrections(TEXT, present, {3: "My guest keeps 40 hives."})
    assert laid.both_changed == [BothChanged(3, (3,), can_be_replaced=True)]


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
    assert not laid.places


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
            for index, place in laid.places.items():
                present[place] = hand_in[index]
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


def test_a_sentence_of_the_same_words_is_told_apart_by_its_time():
    """Somebody else has made the first sentence read like the second."""
    base = ["Hello.", "Goodbye."]
    present = ["Goodbye.", "Goodbye."]
    times = [(0, 900), (1000, 2000)]
    laid = lay_corrections(base, present, {1: "Farewell."}, times, times)
    assert laid.places == {1: 1}
    assert not laid.both_changed


def test_a_sentence_that_now_reads_like_the_next_one_is_not_taken_for_it():
    """Somebody else rewrote the first two, and the first now has the words of the second."""
    times = [(0, 900), (1000, 1900), (2000, 2900)]
    laid = lay_corrections(
        ["Yes.", "No.", "Yes."], ["No.", "Maybe.", "Yes."], {1: "Never."}, times, times
    )
    assert not laid.places
    assert laid.both_changed == [BothChanged(1, (0, 1))]


@pytest.mark.parametrize("correction", ["Hello.", "Farewell."])
def test_a_text_moved_by_just_one_sentence_leaves_the_choice_to_a_person(correction):
    """Each sentence now stands at the time of the one after it."""
    laid = lay_corrections(
        ["Hello.", "Goodbye."],
        ["Hello.", "Goodbye."],
        {1: correction},
        [(0, 900), (1000, 1900)],
        [(1000, 1900), (2000, 2900)],
    )
    assert not laid.places
    assert not laid.already_there
    assert laid.both_changed == [BothChanged(1, (0, 1))]


def test_two_who_speak_at_once_are_told_apart_by_their_words():
    laid = lay_corrections(
        ["Good night."],
        ["Bye!", "Good night."],
        {0: "Good night, Ann."},
        [(0, 900)],
        [(0, 900)] * 2,
    )
    assert laid.places == {0: 1}


def test_of_two_who_said_the_same_at_once_nobody_is_overwritten():
    """One of them was rewritten since, and the correction does not say whose it was."""
    at_once = [(0, 900), (0, 900)]
    laid = lay_corrections(
        ["Yes.", "Yes."], ["Absolutely.", "Yes."], {0: "Certainly."}, at_once, at_once
    )
    assert not laid.places
    assert [change.can_be_replaced for change in laid.both_changed] == [False]
    laid = lay_corrections(["Yes."] * 2, ["Yes."] * 2, {0: "Certainly."}, at_once, at_once)
    assert laid.places == {0: 0}


def test_a_sentence_that_was_moved_past_another_is_still_found():
    laid = lay_corrections(
        ["Hello.", "Goodbye."],
        ["Goodbye.", "Hello."],
        {0: "Hi!"},
        [(0, 900), (1000, 1900)],
        [(1000, 1900), (2000, 2900)],
    )
    assert laid.places == {0: 1}


def test_a_space_more_is_no_correction():
    laid = lay_corrections(["Hello."], ["Hello."], {0: "Hello. "}, [(0, 900)], [(0, 900)])
    assert laid.already_there == {0: 0}


def test_where_not_even_the_time_tells_sentences_apart_a_person_is_asked():
    base = ["Hello.", "Goodbye."]
    present = ["Goodbye.", "Goodbye."]
    for times in ((), ([(0, 900), (1000, 2000)], [(50, 950), (1050, 2050)])):
        laid = lay_corrections(base, present, {1: "Farewell."}, *times)
        assert not laid.places
        assert [both.base for both in laid.both_changed] == [1]


def test_times_that_moved_do_not_hold_up_what_the_sentences_around_it_make_clear():
    times = [(1000 * index, 1000 * index + 900) for index in range(len(TEXT))]
    later = [(start + 40, end + 40) for start, end in times]
    laid = lay_corrections(TEXT, _with(at1="Bees!"), {2: "Yes!", 4: "Yes, yes."}, times, later)
    assert laid.places == {2: 2, 4: 4}
    assert not laid.both_changed


def test_a_hand_in_is_laid_by_the_times_of_its_sentences():
    def version(*texts):
        return [
            {
                "id": f"p{index}",
                "text": text,
                "start_ms": 1000 * index,
                "end_ms": 1000 * index + 900,
            }
            for index, text in enumerate(texts)
        ]

    laid = lay_hand_in(
        version("Hello.", "Goodbye."),
        version("Goodbye.", "Goodbye."),
        [{"segment_id": "p1", "text": "Farewell."}],
    )
    assert [(change.state, change.present[0]["id"]) for change in laid] == [("free", "p1")]
