"""English that eSpeak NG misreads is written out for Kokoro in audio.cpp."""

import pytest

from pandrator.logic import tts_handler
from pandrator.logic.espeak_english import prepare_english_for_espeak


@pytest.mark.parametrize(
    ("written", "spoken"),
    [
        # A stop is a pause to eSpeak.
        ("“Mr. Darcy,” said Mrs. Bennet.", "“Mr Darcy,” said Mrs Bennet."),
        (
            "Dr. Watson met Lt. St. Clair in St. Louis.",
            "Dr Watson met Lieutenant Saint Clair in Saint Louis.",
        ),
        ("J. R. R. Tolkien and John F. Kennedy", "J R R Tolkien and John F Kennedy"),
        ("He left for the U.S. The army stayed.", "He left for the U S. The army stayed."),
        ("At 9:30 a.m. he rose; at 5 p.m. She slept.", "At 9:30 A M he rose; at 5 P M. She slept."),
        ("221B Baker St. in London", "221B Baker Street in London"),
        ("Apples, pears, etc. The end.", "Apples, pears, et cetera. The end."),
        # Money.
        ("It cost $4.50.", "It cost 4 dollars and 50 cents."),
        ("£1, £0.05 and €1.01", "1 pound, 5 pence and 1 euro and 1 cent"),
        ("$3 million, £2.5m, £ 30,000;", "3 million dollars, 2.5 million pounds, 30,000 pounds;"),
        # Years.
        (
            "in 1984, 1905 and 1900",
            "in nineteen eighty-four, nineteen oh five and nineteen hundred",
        ),
        ("the 1930s and 1914–18", "the nineteen thirties and nineteen fourteen to eighteen"),
        ("1984’s best; 2015", "nineteen eighty-four’s best; twenty fifteen"),
        # Roman numerals.
        ("Chapter IV begins.", "Chapter 4 begins."),
        ("XLIV.", "44."),
        ("World War II and World War I.", "World War 2 and World War 1."),
        ("Henry VIII and Louis XIV’s wars", "Henry the eighth and Louis the fourteenth’s wars"),
        ("Henry I of England", "Henry the first of England"),
        ("No. 5, vol. II, pp. 3-5", "number 5, Volume 2, pages 3-5"),
        ("They put an IV in his arm.", "They put an I V in his arm."),
        ("He needed IV fluids in Chapter IV.", "He needed I V fluids in Chapter 4."),
        ("We turned onto Baker St. He followed.", "We turned onto Baker Street. He followed."),
        ("St. Louis and St. John", "Saint Louis and Saint John"),
        # Regnal numerals stay ordinals; Malcolm X is a name, not a ruler.
        (
            "Malcolm X spoke and Malcolm X’s book sold.",
            "Malcolm X spoke and Malcolm X’s book sold.",
        ),
        (
            "Malcolm III of Scotland and Malcolm I of England",
            "Malcolm the third of Scotland and Malcolm the first of England",
        ),
    ],
)
def test_what_espeak_misreads_becomes_words(written, spoken):
    assert prepare_english_for_espeak(written) == spoken


@pytest.mark.parametrize(
    ("written", "spoken"),
    [
        # Number references: a stop, comma, bracket, closing quote or capital follows.
        ("My room is no. 5.", "My room is number 5."),
        ("He lived at “no. 5 Baker Street”.", "He lived at “number 5 Baker Street”."),
        ("Turn to no. 5.", "Turn to number 5."),
        ("See no. 6 and no. 7.", "See number 6 and number 7."),
        ("Paragraph no. 9 says so.", "Paragraph number 9 says so."),
        ("On no. 2 of the list.", "On number 2 of the list."),
        ("No. 5 and No. 6 are ready.", "number 5 and number 6 are ready."),
        ("Read No. 10 first.", "Read number 10 first."),
        ("The notice said “no. 5” in red.", "The notice said “number 5” in red."),
        ("He said no. 5.", "He said number 5."),
        ("It was no. 8 (the third row).", "It was number 8 (the third row)."),
        ("It was no. 8 in the table.", "It was number 8 in the table."),
        ("It was no. 1 in 2019 and later.", "It was number 1 in twenty nineteen and later."),
        # Refusals: a lowercase word follows the number, continuing a sentence.
        ("The answer is no. 5 people came.", "The answer is no. 5 people came."),
        ("The answer is no. 5 men stayed.", "The answer is no. 5 men stayed."),
        ("He said no. 3.5 seconds later he left.", "He said no. 3.5 seconds later he left."),
        ("The answer was no. 1,000 people left.", "The answer was no. 1,000 people left."),
        ("The answer was no. 5 men stayed.", "The answer was no. 5 men stayed."),
        ("She said no. 1 in 5 people agreed.", "She said no. 1 in 5 people agreed."),
        ("He said no. 3 times.", "He said no. 3 times."),
        ("She says no. 12 of them agreed.", "She says no. 12 of them agreed."),
        ("He answered no. 4 letters arrived.", "He answered no. 4 letters arrived."),
        ("They replied no. 2 would come.", "They replied no. 2 would come."),
        ("“no. 5 men stayed,” he wrote.", "“no. 5 men stayed,” he wrote."),
        ('"no. 5 men stayed," she said.', '"no. 5 men stayed," she said.'),
        ("‘no. 5 men stayed,’ they wrote.", "‘no. 5 men stayed,’ they wrote."),
        ("The answer is ‘no. 6 is better’.", "The answer is ‘no. 6 is better’."),
    ],
)
def test_no_before_a_number(written, spoken):
    assert prepare_english_for_espeak(written) == spoken


@pytest.mark.parametrize(
    "text",
    [
        "",
        "I",
        "So did I. Smith agreed.",
        "It was plan B. Then we left.",
        "He took vitamin C. It helped.",
        "The part I played in Letter I sent",
        "Mix the CD, the DC and the XX chromosome.",
        "There were 1984 people, 1,984 books and 1984.5 litres.",
        "In 2008 at 12:30 on 5/11/1984, model A-1984.",
        "Wait... no. Yes.",
    ],
)
def test_ordinary_text_is_left_alone(text):
    assert prepare_english_for_espeak(text) == text


@pytest.mark.parametrize(
    ("model", "settings", "prepared"),
    [
        ("kokoro_82m_q8_0", {"language": "en", "voice": "af_heart"}, True),
        ("kokoro_82m_q8_0", {"language": "en-gb", "voice": "bf_emma"}, True),
        ("kokoro_82m_q8_0", {"language": "fr", "voice": "ff_siwis"}, False),
        ("qwen3_tts_1_7b_customvoice_q8_0", {"language": "en", "voice": "Aiden"}, False),
    ],
)
def test_only_english_for_the_models_that_use_espeak_is_prepared(model, settings, prepared):
    payload = tts_handler._build_audio_cpp_audio_payload(
        "Mr. Darcy paid £3.", {"model": model, **settings}, {}
    )
    assert payload["input"] == ("Mr Darcy paid 3 pounds." if prepared else "Mr. Darcy paid £3.")
