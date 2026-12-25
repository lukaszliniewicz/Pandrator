"""Write numbers as words for a model that reads digits badly.

Reverb-TTS gets its text as written: a 0.9.9 server read "1984" as "YN84" and
"$4.50" as "£14.50", and the same sentences right once they were words.
"""

from __future__ import annotations

import re

from num2words import num2words

from .espeak_english import prepare_english_for_espeak

_DECIMAL_WORDS = {
    "en": "point", "de": "Komma", "es": "coma", "fr": "virgule", "it": "virgola",
    "pl": "przecinek", "pt": "vírgula",
}  # fmt: skip
_PERCENT_WORDS = {
    "en": "percent", "de": "Prozent", "es": "por ciento", "fr": "pour cent", "it": "per cento",
    "pl": "procent", "pt": "por cento",
}  # fmt: skip
_HOUR_WORDS = {"de": " Uhr", "fr": " heures"}
_GERMAN_MONTHS = (
    "Januar|Jänner|Februar|März|April|Mai|Juni|Juli|August|September|Oktober|November|Dezember"
)
_SPACES = "\u00a0\u2009\u202f "
_TIME = re.compile(r"(?<![\d:.,/])([01]?\d|2[0-3]):([0-5]\d)(?![\d:])")


def _number_pattern(marks: str, spaces: str = "") -> re.Pattern[str]:
    # Thousands grouped by one mark throughout ("1.234.567") or by spaces of
    # any width, or plain digits.
    grouped = rf"\d{{1,3}}([{marks}])\d{{3}}(?!\d)(?:\1\d{{3}}(?!\d))*"
    if spaces:
        grouped += rf"|\d{{1,3}}(?:[{spaces}]\d{{3}}(?!\d))+"
    return re.compile(
        rf"(?<![\w.,:/])(?:{grouped}|\d+)(?:[.,]\d+)?(?![\w]|[.,:/]\d)"
    )


# English groups thousands with a comma; "room 5 200 people" is two numbers.
_ENGLISH_NUMBER = _number_pattern(",")
_NUMBER = _number_pattern(".,’'", _SPACES)
_MAXIMUM_DIGITS = 15


def _whole_and_fraction(written: str, thousands: str) -> tuple[str, str]:
    """Split a number at its decimal mark, whichever of the two it uses.

    ``thousands`` groups digits where the text is written; a lone one before
    three digits is that ("1.500" in German), any other lone mark a decimal
    ("3.5 kg").
    """
    plain = re.sub(rf"[{_SPACES}’']", "", written)
    marks = re.findall(r"[.,]", plain)
    if not marks:
        return plain, ""
    whole, fraction = re.split(r"[.,](?=\d+$)", plain, maxsplit=1)
    if len(set(marks)) == 1 and (
        len(marks) > 1
        or (
            marks[0] == thousands
            and len(fraction) == 3
            and len(whole) <= 3
            and not whole.startswith("0")
        )
    ):
        return re.sub(r"[.,]", "", plain), ""
    return re.sub(r"[.,]", "", whole), fraction


def spell_out_numbers(text: str, language: str) -> str:
    """Return ``text`` with its numbers and times written out in ``language``.

    A language this does not know keeps its digits.
    """
    base = language.replace("_", "-").split("-", 1)[0].casefold()
    if base not in _DECIMAL_WORDS:
        return text

    def say(number: str, form: str = "cardinal") -> str:
        return str(num2words(int(number), lang=base, to=form)).replace(",", "")

    def time(match: re.Match[str]) -> str:
        hour, minutes = match.groups()
        oh = "oh " if base == "en" and minutes[0] == "0" else ""
        spoken = f" {oh}{say(minutes)}" if int(minutes) else ""
        return f"{say(hour)}{_HOUR_WORDS.get(base, '')}{spoken}"

    def words(match: re.Match[str]) -> str:
        written = match[0]
        if sum(character.isdigit() for character in written) > _MAXIMUM_DIGITS:
            return written
        whole, fraction = _whole_and_fraction(written, "," if base == "en" else ".")
        # German reads a year in hundreds: neunzehnhundertvierundachtzig.
        year = base == "de" and re.fullmatch(r"1[1-9]\d\d", written)
        spoken = say(whole, "year" if year else "cardinal")
        if not fraction:
            return spoken
        together = base != "en" and len(fraction) == 2 and fraction[0] != "0"
        digits = [fraction] if together else list(fraction)
        return " ".join([spoken, _DECIMAL_WORDS[base], *(say(digit) for digit in digits)])

    if base == "en":
        text = prepare_english_for_espeak(text)
        text = re.sub(
            r"\b(\d{1,4})(?:st|nd|rd|th)\b", lambda match: say(match[1], "ordinal"), text
        )
    elif base == "de":
        text = re.sub(
            rf"\b(\d{{1,2}})\.(?=\s(?:{_GERMAN_MONTHS})\b)",
            lambda match: f"{say(match[1], 'ordinal')}n",
            text,
        )
    text = re.sub(rf"(?<=\d)[{_SPACES}]?%", f" {_PERCENT_WORDS[base]}", text)
    return (_ENGLISH_NUMBER if base == "en" else _NUMBER).sub(words, _TIME.sub(time, text))
