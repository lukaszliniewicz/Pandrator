"""Spaces where pieces of text are joined, above all around apostrophes."""

import pytest

from pandrator.logic.dubbing.subtitle_integrity import subtitle_text_integrity
from pandrator.logic.dubbing.text_units import clean_text, join_fragments, join_words


@pytest.mark.parametrize(
    ("pieces", "joined"),
    (
        (("He says:", "'I believe so.'"), "He says: 'I believe so.'"),
        (("He says:", "\u2018I believe so.\u2019"), "He says: \u2018I believe so.\u2019"),
        (("a film called", "'The Lives of Others'"), "a film called 'The Lives of Others'"),
        (("in", "\u2019s avonds"), "in \u2019s avonds"),
        (("op", "'t moment"), "op 't moment"),
        (("dis", "'n boom"), "dis 'n boom"),
        (("rock", "'n' roll"), "rock 'n' roll"),
        (("give", "'em a hand"), "give 'em a hand"),
        (("the dogs'", "tails"), "the dogs' tails"),
        (("('t is waar", ")"), "('t is waar)"),
        (("(", "'t is waar)"), "('t is waar)"),
        # A quotation mark that closes stays with its word.
        (("'Stop", "'"), "'Stop'"),
        (("\u2018Stop", "\u2019, he said"), "\u2018Stop\u2019, he said"),
        (("\u2018Stop", "\u2019\u2014then silence"), "\u2018Stop\u2019\u2014then silence"),
        (("dijo:", "'\u00bfQu\u00e9?'"), "dijo: '\u00bfQu\u00e9?'"),
        (("\u201eStopp", "\u201c, sagte er"), "\u201eStopp\u201c, sagte er"),
        (("Powiedzia\u0142:", "\u201eTak\u201d"), "Powiedzia\u0142: \u201eTak\u201d"),
        (("\u2018\u4f60\u597d", "\u2019\u4ed6\u8bf4"), "\u2018\u4f60\u597d\u2019\u4ed6\u8bf4"),
    ),
)
def test_pieces_keep_the_space_that_was_between_them(pieces, joined):
    assert join_fragments(pieces) == joined
    assert clean_text("\n".join(pieces)) == joined


@pytest.mark.parametrize(
    ("words", "language", "joined"),
    (
        (("it", "'s", "fine"), "en", "it's fine"),
        (("it", "'s fine"), "", "it's fine"),
        (("don", "\u2019t", "go"), "en-GB", "don\u2019t go"),
        (("we", "'re", "here,", "aren", "'t?"), "", "we're here, aren't?"),
        (("in", "'s", "avonds"), "nl", "in 's avonds"),
        (("op", "\u2019t", "moment"), "nl-NL", "op \u2019t moment"),
        (("he", "said:", "'Stop", "it.'"), "en", "he said: 'Stop it.'"),
        (("rock", "'n'", "roll"), "en", "rock 'n' roll"),
    ),
)
def test_a_recogniser_may_report_an_ending_as_a_word(words, language, joined):
    assert join_words(words, language) == joined


@pytest.mark.parametrize("second", ("'I believe so.'", "'t is waar.", "'s Avonds niet."))
def test_joined_captions_pass_the_check_of_the_accepted_text(second):
    def srt(*texts):
        return "\n\n".join(
            f"{index}\n00:00:0{index},000 --> 00:00:0{index},900\n{text}"
            for index, text in enumerate(texts, 1)
        )

    joined = join_fragments(("He says:", second))
    assert subtitle_text_integrity(srt("He says:", second), srt(joined))["matches"]
