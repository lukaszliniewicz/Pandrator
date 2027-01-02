"""What becomes of the passages when somebody edits the rows of a subtitle."""

from __future__ import annotations

from dataclasses import replace

import pytest

from pandrator.logic.dubbing.row_passages import Row, passages_for_rows


def _passage(name, start, end, text, speaker="Ada", cues=(), **more):
    return {
        "id": name,
        "start_ms": start,
        "end_ms": end,
        "text": text,
        "speaker": speaker,
        "source_cue_ids": list(cues),
        **more,
    }


# The second row holds the end of one sentence and the beginning of the next.
PASSAGES = [
    _passage("p1", 0, 2900, "Good evening and welcome.", cues=["a"], evidence_ids=["e1"]),
    _passage("p2", 3000, 6500, "Tonight we talk about bees and honey.", cues=["b", "c"]),
    _passage("p3", 6600, 9000, "My guest keeps forty hives.", cues=["c"]),
    _passage("p4", 9500, 11000, "Thank you for having me.", "Ben", cues=["d"], turn_id="t2"),
]
ROWS = [
    Row("Good evening\nand welcome.", 0, 2950, "Ada", "a"),
    Row("Tonight we talk about", 3000, 5000, "Ada", "b"),
    Row("bees and honey. My guest\nkeeps forty hives.", 5050, 9000, "Ada", "c"),
    Row("Thank you for having me.", 9500, 11000, "Ben", "d"),
]


def _kept(rows=ROWS):
    return [replace(row, id="", origins=(row.id,)) for row in rows]


def _plain(passage):
    return {key: value for key, value in passage.items() if key != "source_passage_ids"}


def _texts(result):
    return [passage["text"] for passage in result.passages]


def _after(new):
    return passages_for_rows(PASSAGES, ROWS, new)


def test_rows_that_nobody_changed_keep_every_passage():
    result = _after(_kept())
    assert [_plain(passage) for passage in result.passages] == PASSAGES
    assert [passage["source_passage_ids"] for passage in result.passages] == [
        ["p1"],
        ["p2"],
        ["p3"],
        ["p4"],
    ]
    assert result.owners == [(0,), (1,), (1, 2), (3,)]


def test_a_word_in_a_row_of_two_passages_changes_one_of_them():
    rows = _kept()
    rows[2] = replace(rows[2], text="wasps and honey. My guest\nkeeps forty hives.")
    result = _after(rows)
    assert _texts(result)[1:3] == [
        "Tonight we talk about wasps and honey.",
        "My guest keeps forty hives.",
    ]
    assert [(item["start_ms"], item["end_ms"]) for item in result.passages] == [
        (item["start_ms"], item["end_ms"]) for item in PASSAGES
    ]


def test_a_row_of_two_passages_can_be_split_anywhere():
    rows = _kept()
    rows[2:3] = [
        Row("bees and honey. My", 5050, 6700, "Ada", origins=("c",)),
        Row("guest keeps forty hives.", 6700, 9000, "Ada", origins=("c",)),
    ]
    result = _after(rows)
    assert _texts(result) == [passage["text"] for passage in PASSAGES]
    assert result.owners == [(0,), (1,), (1, 2), (2,), (3,)]


def test_joined_rows_keep_their_two_passages_and_an_end_that_moved_moves_the_passage():
    rows = _kept()
    rows[0:2] = [
        Row("Good evening and welcome.\nTonight we talk about", 0, 5000, "Ada", origins=("a", "b"))
    ]
    rows[-1] = replace(rows[-1], end_ms=12000)
    result = _after(rows)
    assert _texts(result) == [passage["text"] for passage in PASSAGES]
    assert result.owners[0] == (0, 1)
    assert [(item["start_ms"], item["end_ms"]) for item in result.passages] == [
        (0, 2900),
        (3000, 6500),
        (6600, 9000),
        (9500, 12000),
    ]
    # Whatever else is known about a passage goes on with it.
    assert result.passages[0]["evidence_ids"] == ["e1"]
    assert result.passages[3]["turn_id"] == "t2"


def test_a_line_break_alone_changes_no_sentence():
    rows = _kept()
    rows[1] = replace(rows[1], text="Tonight\nwe talk about")
    assert [_plain(passage) for passage in _after(rows).passages] == PASSAGES


def test_a_speaker_who_takes_over_in_the_middle_divides_the_passage():
    rows = _kept()
    rows[1] = replace(rows[1], speaker="Ben")
    result = _after(rows)
    assert [(item["speaker"], item["text"]) for item in result.passages][1:3] == [
        ("Ben", "Tonight we talk about"),
        ("Ada", "bees and honey."),
    ]
    assert [item["source_passage_ids"] for item in result.passages][1:3] == [["p2"], ["p2"]]


def test_a_sentence_moved_into_another_one_divides_it():
    """Words keep the order in which the rows show them."""
    rows = _kept()
    rows[1:3] = [
        Row("Tonight we talk about", 3000, 4000, "Ada", origins=("b",)),
        Row("Good evening\nand welcome.", 4000, 4500, "Ada", origins=("a",)),
        rows[2],
    ]
    result = _after(rows[1:])
    assert _texts(result)[:3] == [
        "Tonight we talk about",
        "Good evening and welcome.",
        "bees and honey.",
    ]
    ends = [item["end_ms"] for item in result.passages[:2]]
    assert ends[0] <= result.passages[1]["start_ms"] and ends[1] <= result.passages[2]["start_ms"]


def test_a_full_stop_before_a_bracket_stays_with_its_sentence():
    """A row ends between the two signs, and the next sentence has a full stop as well."""
    passages = [
        _passage("p1", 0, 5000, "祖母は言いました。「太陽のようで、月のようです」"),
        _passage("p2", 6000, 9000, "それが道でした。当時の私は"),
    ]
    old = [
        Row("祖母は言いました。", 0, 1500, "Ada", "a"),
        Row("「太陽のようで、\n月のようです」", 1600, 5000, "Ada", "b"),
        Row("それが道でした。\n当時の私は", 6000, 9000, "Ada", "c"),
    ]
    rows = _kept(old)
    rows.insert(1, Row("Yes.", 1500, 1600, "Ada"))
    assert _texts(passages_for_rows(passages, old, rows)) == [
        "祖母は言いました。",
        "Yes.",
        "「太陽のようで、月のようです」",
        "それが道でした。当時の私は",
    ]


def test_a_name_in_small_letters_is_the_same_speaker():
    rows = _kept()
    rows.insert(2, Row("Excuse me.", 5000, 5040, "ada"))
    assert _texts(_after(rows))[1:4] == ["Tonight we talk about", "Excuse me.", "bees and honey."]


def test_what_is_known_from_the_recording_goes_when_the_row_no_longer_covers_it():
    """A row can be shown longer than its words; shortened, it may end before them."""
    passage = {"id": "p1", "text": "Good evening.", "speaker": "", "start_ms": 1000, "end_ms": 1900}
    old = [Row("Good evening.", 0, 2000, "", "a")]
    for start, end, spoken in [
        (0, 500, (0, 500)),
        (1950, 2000, (1950, 2000)),
        (0, 1500, (1000, 1500)),
    ]:
        new = [Row("Good evening.", start, end, "", "", ("a",))]
        (after,) = passages_for_rows([passage], old, new).passages
        assert (after["start_ms"], after["end_ms"]) == spoken


def test_two_voices_without_names_that_spoke_at_once_stay_as_they_were():
    passages = [
        _passage("p1", 0, 6000, "One two three four.", "", ["a", "c"]),
        _passage("p2", 2000, 4000, "Five six.", "", ["b"]),
        _passage("p3", 7000, 8000, "Seven.", "", ["d"]),
    ]
    old = [
        Row("One two", 0, 2000, "", "a"),
        Row("Five six.", 2000, 4000, "", "b"),
        Row("three four.", 4000, 6000, "", "c"),
        Row("Seven.", 7000, 8000, "", "d"),
    ]
    new = _kept(old)
    new[3] = replace(new[3], text="Eight.")
    result = passages_for_rows(passages, old, new)
    assert _texts(result) == ["One two three four.", "Five six.", "Eight."]


@pytest.mark.parametrize(
    ("text", "rows"),
    [
        ("ฉันรักแมว และหมา", ["ฉันรัก", "แมว และหมา"]),
        ("ฉันรักแมว และหมา", ["ฉันรัก\nแมว และหมา"]),
        ("ฉันรักแมวมากๆเพราะ ฉันรักแมวมากๆ เพราะ", ["ฉันรักแมวมากๆเพราะ ฉันรักแมวมากๆ", "เพราะ"]),
        ("今日は蜂の話です。", ["今日は蜂の\n話です。"]),
        ("Il y a 1\u202f000 abeilles ici.", ["Il y a 1\u202f000", "abeilles\nici."]),
        ("Il y a 1\u202f000 abeilles.", ["Il y a 1", "000 abeilles."]),
    ],
    ids=[
        "Thai, divided",
        "Thai, lines",
        "Thai, the same words twice",
        "Japanese, lines",
        "a narrow space",
        "a narrow space at the seam",
    ],
)
def test_a_sentence_keeps_its_own_spaces_however_it_is_divided(text, rows):
    passages = [_passage("p1", 0, 4000, text, cues=["a"])]
    old = [Row(text, 0, 4000, "Ada", "a")]
    length = 4000 // len(rows)
    new = [
        Row(row, length * index, length * (index + 1), "Ada", origins=("a",))
        for index, row in enumerate(rows)
    ]
    assert _texts(passages_for_rows(passages, old, new)) == [text]


def test_something_new_in_the_middle_of_a_sentence_divides_it():
    """Otherwise the sentence would be spoken at the same time as what stands inside it."""
    rows = _kept()
    rows.insert(2, Row("Excuse me.", 5000, 5040, "Ada"))
    result = _after(rows)
    assert _texts(result)[1:4] == ["Tonight we talk about", "Excuse me.", "bees and honey."]
    times = [(item["start_ms"], item["end_ms"]) for item in result.passages[1:4]]
    assert times == [(3000, 5000), (5000, 5040), (5050, 6500)]
    # Somebody else who speaks meanwhile divides nothing.
    rows[2] = replace(rows[2], speaker="Ben")
    assert "Tonight we talk about bees and honey." in _texts(_after(rows))


def test_a_longer_row_does_not_reach_into_a_sentence_that_began_before_its_own_row():
    passages = [
        _passage("p1", 0, 2000, "One two.", cues=["a"]),
        _passage("p2", 2500, 5000, "Three.", cues=["b"]),
    ]
    rows = [Row("One two.", 0, 2000, "Ada", "a"), Row("Three.", 3000, 5000, "Ada", "b")]
    longer, second = _kept(rows)
    result = passages_for_rows(passages, rows, [replace(longer, end_ms=2900), second])
    times = [(item["start_ms"], item["end_ms"]) for item in result.passages]
    assert times == [(0, 2500), (2500, 5000)]


def test_deleted_and_new_rows():
    rows = _kept()
    rows[3] = Row("The guest arrives.", 9500, 11000, "Ben")
    result = _after(rows)
    assert _texts(result)[-1] == "The guest arrives."
    assert result.passages[-1]["source_passage_ids"] == []
    assert "p4" not in {value for item in result.passages for value in item["source_passage_ids"]}
    assert _texts(_after(rows[:1])) == ["Good evening and welcome."]


def test_text_without_spaces_is_followed_letter_by_letter():
    passages = [
        _passage("p1", 0, 2000, "今晩は蜂の話です。", cues=["a"]),
        _passage("p2", 2000, 4000, "お客様は養蜂家です。", cues=["a"]),
    ]
    old = [Row("今晩は蜂の話です。お客様\nは養蜂家です。", 0, 4000, "Ada", "a")]
    new = [
        Row("今晩は蜜の話です。", 0, 2000, "Ada", origins=("a",)),
        Row("お客様は養蜂家です。", 2000, 4000, "Ada", origins=("a",)),
    ]
    result = passages_for_rows(passages, old, new)
    assert _texts(result) == ["今晩は蜜の話です。", "お客様は養蜂家です。"]
    assert result.owners == [(0,), (1,)]


@pytest.mark.parametrize("at", range(1, 8))
def test_two_passages_in_one_row_do_not_overlap_wherever_it_is_cut(at):
    words = ROWS[2].text.split()
    moment = 5050 + 490 * at
    rows = _kept()
    rows[2:3] = [
        Row(" ".join(words[:at]), 5050, moment, "Ada", origins=("c",)),
        Row(" ".join(words[at:]), moment, 9000, "Ada", origins=("c",)),
    ]
    passages = _after(rows).passages
    for earlier, later in zip(passages, passages[1:], strict=False):
        assert earlier["start_ms"] < earlier["end_ms"] <= later["start_ms"]
