from __future__ import annotations

import random

import pytest

from pandrator.logic.speech_block_match import (
    DERIVED,
    EDITED,
    SAME,
    derived_slice,
    match_blocks,
)

SENTENCES = [
    "The request was rejected by the committee on a wet Tuesday.",
    "Yet this defeat would prove temporary, as such defeats often do.",
    "Membership doubled soon afterwards, to the surprise of the founders.",
    "“Yes,” she said.",
    "“No,” he said.",
    "Nobody in the hall had expected the vote to go that way at all.",
    "A second meeting was called for the following spring in Amsterdam.",
    "“Yes,” she said.",
    "The delegates arrived by train, by ferry and, in one case, on foot.",
    "What followed is the subject of the remaining chapters of this book.",
]


def _found(old, new):
    return [(match.kind, match.parents, match.new) for match in match_blocks(old, new)]


def test_identical_lists_match_block_for_block():
    assert _found(SENTENCES, list(SENTENCES)) == [
        (SAME, (index,), index) for index in range(len(SENTENCES))
    ]


def test_a_short_line_after_a_change_is_still_the_same_text():
    long_one = "A long sentence that anchors the first place firmly."
    long_two = "Another long sentence that anchors the second place firmly."
    old = ["Yes.", long_one, "Yes.", long_two, "Yes."]
    new = ["Yes.", long_one, "Yes.", long_two.replace("anchors", "holds"), "Yes."]
    assert _found(old, new) == [
        (SAME, (0,), 0),
        (SAME, (1,), 1),
        (SAME, (2,), 2),
        (EDITED, (3,), 3),
        (SAME, (4,), 4),
    ]


def test_repeated_lines_are_matched_by_position():
    # Three identical lines, with the last one dropped from the new cut.
    old = ["“Yes.”", "A long sentence that anchors the place firmly.", "“Yes.”", "“Yes.”"]
    new = ["“Yes.”", "A long sentence that anchors the place firmly.", "“Yes.”"]
    assert _found(old, new) == [(SAME, (0,), 0), (SAME, (1,), 1), (SAME, (2,), 2)]


def test_other_boundaries_over_the_same_words_are_derived():
    old = [" ".join(SENTENCES[0:2]), " ".join(SENTENCES[2:4]), SENTENCES[4]]
    new = [SENTENCES[0], " ".join(SENTENCES[1:3]), " ".join(SENTENCES[3:5])]
    matches = match_blocks(old, new)
    assert [(match.kind, match.parents) for match in matches] == [
        (DERIVED, (0,)),
        (DERIVED, (0, 1)),
        (DERIVED, (1, 2)),
    ]
    # The second block begins after the first sentence of its first parent.
    assert matches[0].skip == 0
    assert matches[1].skip == len("".join(SENTENCES[0].split()))


def test_a_block_between_shared_boundaries_stays_the_same_block():
    old = [SENTENCES[0], SENTENCES[1], SENTENCES[2], SENTENCES[3], SENTENCES[4]]
    new = [" ".join(SENTENCES[0:2]), SENTENCES[2], SENTENCES[3] + "\n\n" + SENTENCES[4]]
    assert _found(old, new) == [
        (DERIVED, (0, 1), 0),
        (SAME, (2,), 1),
        (DERIVED, (3, 4), 2),
    ]


def test_an_edit_inside_one_block_is_edited_and_its_neighbours_are_same():
    new = list(SENTENCES)
    new[5] = new[5].replace("expected", "foreseen")
    found = _found(SENTENCES, new)
    assert found[5] == (EDITED, (5,), 5)
    assert [kind for kind, _parents, _new in found].count(SAME) == len(SENTENCES) - 1


def test_several_edits_far_apart_each_stay_local():
    old = SENTENCES * 20
    new = list(old)
    for index in (3, 77, 150):
        new[index] = new[index] + " Indeed."
    found = _found(old, new)
    assert [entry for entry in found if entry[0] == EDITED] == [
        (EDITED, (index,), index) for index in (3, 77, 150)
    ]
    assert len(found) == len(old)


def test_added_and_removed_blocks_have_no_counterpart():
    added = [*SENTENCES[:4], "An entirely new paragraph was added here by the editor.", *SENTENCES[4:]]
    found = _found(SENTENCES, added)
    assert [kind for kind, _parents, _new in found] == [SAME] * len(SENTENCES)
    assert 4 not in {new for _kind, _parents, new in found}
    removed = [*SENTENCES[:6], *SENTENCES[7:]]
    found = _found(SENTENCES, removed)
    assert [kind for kind, _parents, _new in found] == [SAME] * (len(SENTENCES) - 1)
    assert 6 not in {parent for _kind, parents, _new in found for parent in parents}


def test_an_edit_with_new_boundaries_costs_only_the_block_that_holds_it():
    old = [
        SENTENCES[0],
        " ".join(SENTENCES[1:3]),
        " ".join(SENTENCES[3:5]),
        SENTENCES[5],
    ]
    new = [
        SENTENCES[0],
        SENTENCES[1].replace("temporary", "brief") + " " + SENTENCES[2] + " " + SENTENCES[3],
        SENTENCES[4],
        SENTENCES[5],
    ]
    assert _found(old, new) == [
        (SAME, (0,), 0),
        # The block that holds the edit stands where the second block stood.
        (EDITED, (1,), 1),
        # Unchanged text of the third old block, cut at another boundary.
        (DERIVED, (2,), 2),
        (SAME, (3,), 3),
    ]


def test_neighbouring_blocks_changed_together_are_each_edited():
    new = list(SENTENCES)
    new[1] = new[1].replace("temporary", "brief")
    new[2] = "Short."
    assert _found(SENTENCES, new)[:4] == [
        (SAME, (0,), 0),
        (EDITED, (1,), 1),
        (EDITED, (2,), 2),
        (SAME, (3,), 3),
    ]


def test_text_without_spaces_is_matched_by_character():
    old = ["吾輩は猫である。", "名前はまだ無い。", "どこで生れたかとんと見当がつかぬ。"]
    new = ["吾輩は猫である。名前はまだ無い。", "どこで生れたかとんと見当がつかぬ。"]
    assert _found(old, new) == [(DERIVED, (0, 1), 0), (SAME, (2,), 1)]


def test_a_change_of_whitespace_alone_is_an_edit_of_that_block():
    old = ["“Hi.”\n\n“Hello.”", SENTENCES[0]]
    new = ["“Hi.” “Hello.”", SENTENCES[0]]
    assert _found(old, new) == [(EDITED, (0,), 0), (SAME, (1,), 1)]


def test_blank_blocks_are_never_matched():
    old = [SENTENCES[0], "  ", SENTENCES[1]]
    new = ["", SENTENCES[0], SENTENCES[1]]
    assert _found(old, new) == [(SAME, (0,), 1), (SAME, (2,), 2)]


def test_unrelated_texts_give_no_matches():
    assert match_blocks(SENTENCES[:3], SENTENCES[5:9]) == []
    assert match_blocks([], SENTENCES) == []
    assert match_blocks(SENTENCES, []) == []


def test_a_replaced_block_between_unchanged_neighbours_is_edited():
    new = list(SENTENCES)
    new[2] = "Something else entirely was written in this place instead."
    assert _found(SENTENCES, new)[2] == (EDITED, (2,), 2)


@pytest.mark.parametrize("seed", range(20))
def test_every_match_holds_for_random_cuts_and_edits(seed):
    rng = random.Random(seed)
    words = [f"w{rng.randrange(400)}" for _ in range(3000)]

    def cut(source):
        blocks, start = [], 0
        while start < len(source):
            size = rng.randrange(3, 40)
            blocks.append(" ".join(source[start : start + size]))
            start += size
        return blocks

    edited = list(words)
    edits = rng.randrange(0, 6)
    for _ in range(edits):
        position = rng.randrange(len(edited))
        action = rng.choice(["replace", "insert", "delete"])
        if action == "replace":
            edited[position] = "changed"
        elif action == "insert":
            edited[position:position] = ["added"] * rng.randrange(1, 60)
        else:
            del edited[position : position + rng.randrange(1, 60)]
    old, new = cut(words), cut(edited)
    matches = match_blocks(old, new)
    assert [match.new for match in matches] == sorted({match.new for match in matches})
    for match in matches:
        text = new[match.new]
        parents = [old[index] for index in match.parents]
        assert list(match.parents) == list(range(match.parents[0], match.parents[-1] + 1))
        if match.kind == SAME:
            assert parents == [text]
        elif match.kind == EDITED:
            assert len(parents) == 1 and parents[0] != text
        else:
            placed = derived_slice(parents, text, match.skip)
            assert placed is not None
            assert placed.text[placed.start : placed.end] == text
            joined = parents[0]
            for seam, parent in zip(placed.seams, parents[1:], strict=True):
                joined += seam + parent
            assert joined == placed.text
    # Each edit costs at most the block that holds it and, for an insertion or
    # a deletion, the blocks inside it and the two at its edges.
    assert len(matches) >= len(new) - 5 * edits


def test_parents_are_joined_with_the_whitespace_of_the_new_block():
    placed = derived_slice(["“Hi.”", "“Hello.”"], "“Hi.”\n\n“Hello.”", 0)
    assert placed is not None
    assert (placed.text, placed.seams, placed.start, placed.end) == (
        "“Hi.”\n\n“Hello.”",
        ("\n\n",),
        0,
        15,
    )


def test_a_block_can_be_part_of_one_parent():
    parent = "One two three. Four five."
    placed = derived_slice([parent], "three. Four", 6)
    assert placed is not None
    assert placed.seams == () and parent[placed.start : placed.end] == "three. Four"


def test_a_block_can_begin_inside_its_first_parent_and_end_inside_its_last():
    parents = ["One two three.", "Four five.", "Six seven."]
    placed = derived_slice(parents, "three. Four five. Six", 6)
    assert placed is not None
    assert placed.seams == (" ", " ")
    assert placed.text == "One two three. Four five. Six seven."
    assert placed.text[placed.start : placed.end] == "three. Four five. Six"


def test_text_without_spaces_is_joined_without_spaces():
    placed = derived_slice(["吾輩は猫である。", "名前はまだ無い。"], "吾輩は猫である。名前はまだ無い。", 0)
    assert placed is not None
    assert placed.seams == ("",) and placed.text == "吾輩は猫である。名前はまだ無い。"


def test_a_block_that_is_not_a_slice_of_its_parents_is_refused():
    # The block spaces two words differently from its parent.
    assert derived_slice(["One  two.", "Three."], "One two. Three.", 0) is None
    # Outer whitespace, which a block's stored markup does not cover.
    assert derived_slice([" One.", "Two."], "One. Two.", 0) is None
    # The second parent is not inside the block at all.
    assert derived_slice(["One two.", "Three."], "One two.", 0) is None
    assert derived_slice([], "One.", 0) is None
