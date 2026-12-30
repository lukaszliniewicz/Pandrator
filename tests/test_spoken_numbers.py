"""Reverb-TTS misreads digits, so its requests carry numbers as words."""

import pytest

from pandrator.logic import tts_handler
from pandrator.logic.spoken_numbers import spell_out_numbers


@pytest.mark.parametrize(
    ("language", "written", "spoken"),
    [
        (
            "en",
            "25 books for $4.50 in 1984",
            "twenty-five books for four dollars and fifty cents in nineteen eighty-four",
        ),
        (
            "en-GB",
            "1,500,000 stamps, 3.5 kg",
            "one million five hundred thousand stamps, three point five kg",
        ),
        ("en", "at 9:30 and 10:05 on the 5th", "at nine thirty and ten oh five on the fifth"),
        (
            "de",
            "Am 3. März 1984 um 9:30",
            "Am dritten März neunzehnhundertvierundachtzig um neun Uhr dreißig",
        ),
        (
            "de",
            "1.500.000 Stück für 4,50 Euro",
            "eine Million fünfhunderttausend Stück für vier Komma fünfzig Euro",
        ),
        ("fr", "1 500 timbres", "mille cinq cents timbres"),
        (
            "fr",
            "1\u00a0234 567 timbres",
            "un million deux cent trente-quatre mille cinq cent soixante-sept timbres",
        ),
        ("es", "4,50 euros", "cuatro coma cincuenta euros"),
        ("it", "4,50 euro", "quattro virgola cinquanta euro"),
        ("pl", "25 książek i 4,05 kg", "dwadzieścia pięć książek i cztery przecinek zero pięć kg"),
        ("pt", "25 livros", "vinte e cinco livros"),
        ("en", "25% of it", "twenty-five percent of it"),
        ("en", "In room 5 200 people", "In room five two hundred people"),
        ("de", "25 % davon", "fünfundzwanzig Prozent davon"),
        # The other language's marks keep the value too.
        (
            "fr",
            "Le prix est 1,234,567 euros.",
            "Le prix est un million deux cent trente-quatre mille cinq cent soixante-sept euros.",
        ),
        ("pl", "3.5 kg", "trzy przecinek pięć kg"),
        ("de", "1.500 und 0.500", "eintausendfünfhundert und null Komma fünf null null"),
        (
            "de",
            "1.234,5 und 1,234.5",
            "eintausendzweihundertvierunddreißig Komma fünf und eintausendzweihundertvierunddreißig Komma fünf",
        ),
        ("en", "4,50 of them", "four point five zero of them"),
        (
            "fr",
            "en 1984 500 personnes",
            "en mille neuf cent quatre-vingt-quatre cinq cents personnes",
        ),
    ],
)
def test_numbers_become_words(language, written, spoken):
    assert spell_out_numbers(written, language) == spoken


@pytest.mark.parametrize(
    ("language", "text"),
    [
        ("en", "Nothing to change here."),
        ("en", "Sheet A4, MP3, 1/2 and 192.168.0.1"),
        ("en", "12345678901234567890"),
        ("ru", "25 книг"),
        ("de", "Version 1.2.3"),
    ],
)
def test_what_is_not_a_plain_number_stays(language, text):
    assert spell_out_numbers(text, language) == text


def test_only_reverb_gets_words():
    def sent(model, voice):
        return tts_handler._build_audio_cpp_audio_payload(
            "Kupił 25 książek.", {"model": model, "language": "pl", "voice": voice}, {}
        )["input"]

    assert sent("reverb_tts_q8_0", "pl_male_standard") == "Kupił dwadzieścia pięć książek."
    assert sent("supertonic_3_q8_0", "F1") == "Kupił 25 książek."


def test_only_supertonic_gets_plain_quotation_marks():
    written = "„Guten Tag“, sagte er: «oui», ‚nein‘ und ‹doch› 煖."

    def sent(model, voice):
        return tts_handler._build_audio_cpp_audio_payload(
            written, {"model": model, "language": "de", "voice": voice}, {}
        )["input"]

    assert (
        sent("supertonic_3_q8_0", "F1") == "\"Guten Tag\", sagte er: \"oui\", 'nein' und 'doch' 暖."
    )
    assert sent("higgs_audio_tts_4b_q8_0", "") == written
