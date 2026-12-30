"""Spell out the English that eSpeak NG misreads.

audio.cpp turns text into phonemes for Kokoro with eSpeak NG, which
pauses at the stop of an abbreviation ("Mr. Darcy", "J. R. R. Tolkien") and
reads "$4.50" as "dollar four, fifty", 1984 as "nineteen hundred eighty-four"
and "Chapter IV" as "chapter roman four". The separate Kokoro engine prepares
such text itself. The words here are only for the request: saved text, its
review and its captions keep what the author wrote.
"""

from __future__ import annotations

import re

_TITLES = {
    "Mr": "Mr", "Mrs": "Mrs", "Dr": "Dr", "Ms": "Miz", "Messrs": "Messers",
    "Prof": "Professor", "Rev": "Reverend", "Hon": "Honourable", "Fr": "Father",
    "Capt": "Captain", "Col": "Colonel", "Gen": "General", "Lt": "Lieutenant",
    "Maj": "Major", "Sgt": "Sergeant", "Cpl": "Corporal", "Cmdr": "Commander",
    "Adm": "Admiral", "Gov": "Governor", "Sen": "Senator", "Pres": "President",
    "St": "Saint", "Mt": "Mount", "Ft": "Fort",
}  # fmt: skip
_TITLE = re.compile(rf"\b({'|'.join(_TITLES)})\.(?=\s+[A-Z])")
# Read right without their stop, or never written with one.
_BARE_TITLE = re.compile(r"\b(Ms|Prof|Capt|Lt|Sgt|Cpl|Cmdr)(?=\s+[A-Z])")
_ABBREVIATIONS = (
    (re.compile(r"\bvs?\.(?=\s)"), "versus"),
    (re.compile(r"\be\.\s?g\.,?"), "for example,"),
    (re.compile(r"\bi\.\s?e\.,?"), "that is,"),
    (re.compile(r"\bviz\.,?"), "namely,"),
    (re.compile(r"\b[Nn]os\.\s?(?=\d)"), "numbers "),
    (re.compile(r"\bpp\.\s?(?=\d)"), "pages "),
    (re.compile(r"\bp\.\s?(?=\d)"), "page "),
    (re.compile(r"\b[Vv]ol\.\s?(?=[\dIVX])"), "Volume "),
    (re.compile(r"\b[Cc]h(?:ap)?\.\s?(?=[\dIVX])"), "Chapter "),
)
# Their stop can also be the end of the sentence.
_CLOSING_ABBREVIATIONS = {
    "St": "Street", "Ave": "Avenue", "Rd": "Road", "Blvd": "Boulevard", "Jr": "Junior",
    "Sr": "Senior", "etc": "et cetera", "a.m": "A M", "p.m": "P M", "A.M": "A M", "P.M": "P M",
    "a. m": "A M", "p. m": "P M", "A.D": "A D", "B.C": "B C", "Ph.D": "P H D", "M.D": "M D",
}  # fmt: skip
_CLOSING_ABBREVIATION = re.compile(
    rf"(?<![\w.])({'|'.join(map(re.escape, _CLOSING_ABBREVIATIONS))})\."
)

_CURRENCIES = {
    "$": ("dollar", "dollars", "cent", "cents"),
    "£": ("pound", "pounds", "penny", "pence"),
    "€": ("euro", "euros", "cent", "cents"),
}
_MONEY = re.compile(
    r"([$£€])\s?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?"
    r"(?:\s?(hundred|thousand|million|billion|trillion|bn|[mk])\b)?(?![\d,]*\d)"
)
_SCALES = {"bn": "billion", "m": "million", "k": "thousand"}

_ONES = (
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
    "fifteen sixteen seventeen eighteen nineteen"
).split()
_TENS = "- - twenty thirty forty fifty sixty seventy eighty ninety".split()
# 1984, 1914-18, 1980s. Not 1,984, 1984.5, £1984, no. 1984 or 1984 metres.
_YEAR = re.compile(
    r"(?<![\d$£€#.,:/\w-])(1[1-9]\d\d|20[1-9]\d)(?:(\s?[-–]\s?)(\d{4}|\d\d)|(['’]?s))?"
    r"(?![\d:/%°]|[.,]\d|\w|-\w)"
)
_NOT_A_YEAR = re.compile(
    r"\s+(?:(?:and|or|to)\s+)?(?:dollars?|pounds?|euros?|cents?|miles?|yards?|feet|foot|inches|met(?:er|re)s?|"
    r"kilomet(?:er|re)s?|km|kg|tons?|tonnes?|grams?|people|men|women|children|soldiers|troops|"
    r"copies|pages|words|years|days|hours|minutes|seconds|times|degrees|volts?|watts?|votes|"
    r"horses|ships|guns|houses|acres|barrels|bottles|books|letters|members|others|per\b|percent)\b",
    re.IGNORECASE,
)

# "no. 5" is the issue, but "The answer is no. 5 men stayed." is a refusal and a new sentence.
_NO = re.compile(r"\b([Nn])o\.\s?(\d+)")
_REFUSAL_BEFORE = re.compile(r"\b(?:said|says|answered|replied|is|was)\s*$", re.IGNORECASE)
_OPENING_QUOTES = "“\"'‘"

_ROMAN_DIGITS = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100}
_ROMAN = r"(?=[IVXLC])(?:C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})"
_DIVISIONS = (
    "Chapter|Book|Part|Volume|Act|Scene|Section|Canto|Appendix|Figure|Table|Plate|Article|Phase|"
    "Type|Class|Title|Stage|Level|Psalm|Sonnet|Letter|Lesson|Lecture|Day|Episode|Season|War|"
    "Schedule|Symphony|Sonata|Movement"
)
_DIVISION = re.compile(rf"\b((?i:{_DIVISIONS}))(\s+)({_ROMAN})(?![\w’'])(?=(\.?))", re.ASCII)
_REGNAL = (
    "Albert|Alexander|Alfonso|Amenhotep|Baldwin|Benedict|Boniface|Carl|Casimir|Catherine|Charles|"
    "Christian|Clement|Constantine|Darius|David|Edward|Elizabeth|Eugene|Ferdinand|Francis|"
    "Frederick|George|Gregory|Gustav|Haakon|Henry|Innocent|Ivan|James|John|Joseph|Julius|Leo|"
    "Leopold|Louis|Malcolm|Margaret|Mary|Maximilian|Mehmed|Murad|Napoleon|Nicholas|Oscar|Otto|"
    "Paul|Pedro|Peter|Philip|Pius|Ptolemy|Ramses|Rameses|Richard|Robert|Rudolf|Selim|Sigismund|"
    "Sixtus|Stephen|Thutmose|Umberto|Urban|Victor|Wilhelm|William|Xerxes"
)
_RULER = re.compile(
    rf"\b({_REGNAL})\s+({_ROMAN})(?![\w’'])(?!\.\s*[A-Z])|\b({_REGNAL})\s+({_ROMAN})(?=[’']s\b)"
)
_LONE_ROMAN = re.compile(rf"(?<![\w’'.])((?=[IVX]{{2}}){_ROMAN})(?![\w’'])")
_DRIP = re.compile(
    r"[\s-]+(?:access|antibiotics?|bags?|cannulas?|catheters?|drips?|drugs?|fed|fluids?|infusions?|"
    r"injections?|lines?|medications?|needles?|pain|poles?|pumps?|sites?|stands?|therapy|"
    r"treatments?|tubes?|tubing)\b",
    re.IGNORECASE,
)
_HEADING = re.compile(rf"\s*({_ROMAN})(\.?)\s*")
_ORDINALS = (
    "- first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth "
    "thirteenth fourteenth fifteenth sixteenth seventeenth eighteenth nineteenth twentieth"
).split()

# "J. R. R. Tolkien", "U.S.": letters read one by one, without pauses.
_LETTERS = re.compile(r"(?<![\w.’'])((?:[A-Z]\.\s?)+[A-Z])\.")
_INITIAL = re.compile(r"(?<![\w.’'])([A-HJ-Z])\.(\s+)([A-Z][a-z]+)")
_SENTENCE_STARTS = frozenset(
    "A After All Although An And Another Any As At Before Both But By Did Do Each Even Every For "
    "From Had Has Have He Her Here His How I If In Is It Its Just Let My Never No Nobody Not Nothing "
    "Now Of On Once One Only Or Our Perhaps She Since So Some Still Such That The Their Then There "
    "These They This Those Though To Two Under Until We Well Were What When Where Which While Who "
    "Why Will With Would Yes Yet You Your".split()
)


def _ends_sentence(following: str) -> bool:
    word = re.match(r"[\s”’\"')]*(\w*)", following)
    return word is None or not word[1] or word[1] in _SENTENCE_STARTS


def _title(match: re.Match[str]) -> str:
    # "St. Louis", but "We turned onto Baker St. He followed."
    if match[1] == "St" and _ends_sentence(match.string[match.end() :]):
        return match[0]
    return _TITLES[match[1]]


def _closing_abbreviation(match: re.Match[str]) -> str:
    following = match.string[match.end() :]
    stop = "." if _ends_sentence(following) and not re.match(r"\s*[,;:?!—–-]", following) else ""
    return _CLOSING_ABBREVIATIONS[match[1]] + stop


def _two_digits(number: int) -> str:
    if number < 20:
        return _ONES[number]
    tens, ones = divmod(number, 10)
    return _TENS[tens] + (f"-{_ONES[ones]}" if ones else "")


def _year_words(year: int) -> str:
    century, rest = divmod(year, 100)
    if not rest:
        return f"{_two_digits(century)} hundred"
    return f"{_two_digits(century)} {'oh ' if rest < 10 else ''}{_two_digits(rest)}"


def _decade_words(year: int) -> str:
    words = _year_words(year)
    return words[:-1] + "ies" if words.endswith("ty") else words + "s"


def _year(match: re.Match[str]) -> str:
    year, dash, second, plural = match.groups()
    if not second and (
        _NOT_A_YEAR.match(match.string, match.end())
        or re.search(r"\b(?:number|no\.)\s*$", match.string[: match.start()], re.IGNORECASE)
    ):
        return match[0]
    if plural:
        # 1984's is a possessive; 1980's and 1980s are the decade.
        if int(year) % 10:
            return f"{_year_words(int(year))}’s" if len(plural) > 1 else match[0]
        return _decade_words(int(year))
    if not second:
        return _year_words(int(year))
    if len(second) == 2:
        end = _two_digits(int(second)) if int(second) >= 10 else f"oh {_ONES[int(second)]}"
        return f"{_year_words(int(year))} to {end}"
    if not 1100 <= int(second) < 2100 or 2000 <= int(second) < 2010:
        return f"{_year_words(int(year))} to {second}"
    return f"{_year_words(int(year))} to {_year_words(int(second))}"


def _money(match: re.Match[str]) -> str:
    symbol, whole, fraction, scale = match.groups()
    one, many, small_one, small_many = _CURRENCIES[symbol]
    if scale:
        amount = whole + (f".{fraction}" if fraction else "")
        return f"{amount} {_SCALES.get(scale, scale)} {many}"
    units = int(whole.replace(",", ""))
    if fraction and len(fraction) != 2:
        return f"{whole}.{fraction} {many}"
    small = int(fraction or 0)
    pence = f"{small} {small_one if small == 1 else small_many}" if small else ""
    if not units and pence:
        return pence
    pounds = f"{whole} {one if units == 1 else many}"
    return f"{pounds} and {pence}" if pence else pounds


def _roman_value(numeral: str) -> int:
    values = [_ROMAN_DIGITS[letter] for letter in numeral]
    return sum(
        -value if value < max(values[index:]) else value for index, value in enumerate(values)
    )


def _no(match: re.Match[str]) -> str:
    if match[1] == "n":
        before = match.string[: match.start()]
        if _REFUSAL_BEFORE.search(before) or (before and before[-1] in _OPENING_QUOTES):
            # "5 people came" and "1 in 5 people" begin a new sentence; "no. 8
            # in the table" and "no. 1 in 2019" do not.  The number itself can
            # go on: "3.5 seconds", "1,000 people".
            if re.match(
                r"(?:[.,]\d+)*\s*(?:(?!(?:in|on|at)\b)[a-z]|in (?!(?:1\d|20)\d\d\b)\d)",
                match.string[match.end() :],
            ):
                return match[0]
    return f"number {match[2]}"


def _division(match: re.Match[str]) -> str:
    word, space, numeral, stop = match.groups()
    following = match.string[match.end() :]
    if numeral == "I":
        # "Chapter I begins", but "the part I played".
        if word not in {"Chapter", "Act", "Scene", "Volume", "Canto", "War"} and (
            not word[0].isupper() or re.match(r"\s+[a-z]", following)
        ):
            return match[0]
    elif numeral in {"C", "L"} or (len(numeral) == 1 and not word[0].isupper()):
        return match[0]
    return f"{word}{space}{_roman_value(numeral)}"


def _ruler(match: re.Match[str]) -> str:
    name = match[1] or match[3]
    numeral = match[2] or match[4]
    if name == "Malcolm" and numeral == "X":
        return match[0]  # Malcolm X is a name, not a regnal numeral.
    following = match.string[match.end() :]
    if numeral == "I" and not re.match(
        r"[,;:.!?)]|\s*$|\s+of\b|\s+and\b|\s+was\b|\s+had\b|[’']s\b", following
    ):
        return match[0]
    value = _roman_value(numeral)
    if value >= len(_ORDINALS):
        return match[0]
    return f"{name} the {_ORDINALS[value]}"


def _lone_roman(match: re.Match[str]) -> str:
    before = match.string[: match.start()].rstrip()
    if match[1] == "IV" and (
        re.search(r"\b(?:an|the|his|her|my)$", before, re.IGNORECASE)
        or _DRIP.match(match.string, match.end())
    ):
        return "I V"  # eSpeak reads "an IV" as "an roman four".
    if set(match[1]) == {"X"}:
        return match[0]
    return str(_roman_value(match[1]))


def _letters(match: re.Match[str]) -> str:
    following = match.string[match.end() :]
    stop = "." if _ends_sentence(following) and not re.match(r"\s*[,;:?!—–-]", following) else ""
    return " ".join(re.findall(r"[A-Z]", match[1])) + stop


def _initial(match: re.Match[str]) -> str:
    letter, space, word = match.groups()
    before = match.string[: match.start()].rstrip()
    if word in _SENTENCE_STARTS or (
        before and not re.search(r"(?:[A-Z][\w’'-]*|[.,;:!?“\"(—–-]|\b[a-z]{1,4})$", before)
    ):
        return match[0]
    return f"{letter}{space}{word}"


def prepare_english_for_espeak(text: str) -> str:
    """Return ``text`` with what eSpeak NG misreads written as words."""
    heading = _HEADING.fullmatch(text)
    if heading and heading[1] and heading[1] != "I":
        return f"{_roman_value(heading[1])}{heading[2]}"
    # "St. John" and "St. Louis" first; what is left of "St." is a street.
    result = _TITLE.sub(_title, text)
    result = _BARE_TITLE.sub(lambda match: _TITLES[match[1]], result)
    result = _CLOSING_ABBREVIATION.sub(_closing_abbreviation, result)
    result = _NO.sub(_no, result)
    for pattern, word in _ABBREVIATIONS:
        result = pattern.sub(word, result)
    result = _MONEY.sub(_money, result)
    result = _YEAR.sub(_year, result)
    result = _DIVISION.sub(_division, result)
    result = _RULER.sub(_ruler, result)
    result = _LONE_ROMAN.sub(_lone_roman, result)
    result = _LETTERS.sub(_letters, result)
    return _INITIAL.sub(_initial, result)
