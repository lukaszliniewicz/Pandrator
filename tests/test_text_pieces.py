import random
import unicodedata

import pytest

from pandrator.logic.text_pieces import cut_text, join_pieces, pieces_from_spans

_LONG_SENTENCES = "This is one sentence of a long paragraph. " * 7200
_LONG_UNPUNCTUATED = "word " * 60_000


@pytest.mark.parametrize(
    "text",
    [
        "",
        "\n\n\n",
        "  \r\n \r\n",
        "  spaces at the ends  ",
        "\n\nfirst\n \t \nsecond\r\n\r\nthird\r\r",
        _LONG_SENTENCES,
        _LONG_UNPUNCTUATED,
        "x" * 300_000,
        "これは文です。次の文です。「引用です。」" * 900,
        "👩🏽\u200d💻é\u0301🏳️\u200d🌈" * 4000,
    ],
)
@pytest.mark.parametrize("limit", [1, 7, 500, 20_000])
def test_the_pieces_join_back_into_the_text(text, limit):
    if limit < 500 and len(text) > 100_000:
        text = text[:20_000]
    pieces = cut_text(text, limit)
    assert join_pieces(pieces) == text
    for piece in pieces:
        assert piece.text == piece.text.strip()
        if piece.text:
            assert not unicodedata.category(piece.text[0]).startswith("M")
            assert not piece.text.startswith("\u200d")
            assert not piece.text.endswith("\u200d")
    if limit >= 500:
        assert all(len(piece.text) <= limit for piece in pieces)


def test_random_text_joins_back():
    chooser = random.Random(17)
    alphabet = ["a", "b", " ", " ", "\n", "\r", "\t", ".", "!", "。", '"', "\u0301", "\u200d", "é"]
    for _ in range(3000):
        text = "".join(chooser.choices(alphabet, k=chooser.randint(0, 120)))
        limit = chooser.randint(1, 40)
        pieces = cut_text(text, limit)
        assert join_pieces(pieces) == text, (text, limit)


def test_where_it_cuts():
    def texts(text, limit=100):
        return [piece.text for piece in cut_text(text, limit)]

    assert texts("One.\nStill one.\n \t\nTwo.\r\n\r\nThree.") == [
        "One.\nStill one.",
        "Two.",
        "Three.",
    ]
    assert texts("A CRLF\r\nis one line end.") == ["A CRLF\r\nis one line end."]
    # Sentence ends with their closing marks, then spaces, then the limit.
    assert texts('He said "no." She left the room.', 20) == [
        'He said "no."',
        "She left the room.",
    ]
    assert texts("これは文です。次の文です。", 8) == ["これは文です。", "次の文です。"]
    assert texts("alpha beta gamma", 11) == ["alpha beta", "gamma"]
    assert texts("abcdefgh", 3) == ["abc", "def", "gh"]
    assert texts("ab" + "e\u0301" * 2, 3) == ["ab", "e\u0301", "e\u0301"]


def test_saved_places_must_fit_the_text():
    assert join_pieces(pieces_from_spans("one two", [[0, 3], [4, 7]])) == "one two"
    with pytest.raises(ValueError):
        pieces_from_spans("one", [[0, 9]])
